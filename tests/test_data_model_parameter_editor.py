#!/usr/bin/env python3

"""
Tests for the ParameterEditor class.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2024-2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

import csv
import json
from collections.abc import Callable
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, call, patch

import pytest

from ardupilot_methodic_configurator.backend_filesystem import LocalFilesystem
from ardupilot_methodic_configurator.backend_filesystem_configuration_steps import ConfigurationSteps
from ardupilot_methodic_configurator.backend_flightcontroller_protocols import FileUploadCheckStatus, FileUploadResult
from ardupilot_methodic_configurator.data_model_ardupilot_parameter import (
    ArduPilotParameter,
    ParameterForcedOrDerivedError,
    ParameterOutOfRangeError,
    ParameterUnchangedError,
)
from ardupilot_methodic_configurator.data_model_par_dict import Par, ParamFileError, ParDict
from ardupilot_methodic_configurator.data_model_parameter_editor import (
    FcParameterCopyResult,
    InvalidParameterNameError,
    OperationNotPossibleError,
    ParameterEditor,
    ParameterValueUpdateStatus,
)
from ardupilot_methodic_configurator.data_model_safe_evaluator import ConfigurationStepEvalError
from ardupilot_methodic_configurator.plugins.frontend_tkinter_helpers import refresh_parameter_editor_after_calibration
from ardupilot_methodic_configurator.plugins.plugin_constants import (
    PLUGIN_AHRS_ORIENTATION,
    PLUGIN_BATTERY_MONITOR,
    PLUGIN_COMPASS_CALIBRATION,
    PLUGIN_ESC_RPM_SCALE,
    PLUGIN_MOTOR_TEST,
    PLUGIN_PLANE_SERVO_SETUP,
    PLUGIN_SERVO_OUT,
)
from ardupilot_methodic_configurator.tempcal_imu import CalibrationError, CalibrationResult

# pylint: disable=redefined-outer-name, too-many-lines, protected-access

# A plugin entry gated on QuadPlane enable, written the way configuration step files express it.
QUADPLANE_GATED_SERVO_OUT_PLUGIN = {
    "name": PLUGIN_SERVO_OUT,
    "placement": "left",
    "if": "fc_parameters.get('Q_ENABLE', 0) != 0 if is_fc_link_connected else saved_parameters.get('Q_ENABLE', 0) != 0",
}


@pytest.fixture
def mock_flight_controller() -> MagicMock:
    """Fixture providing a mock flight controller with realistic test data."""
    mock_fc = MagicMock()
    mock_fc.fc_parameters = {"PARAM1": 1.0, "PARAM2": 3.0}
    # Configure set_param to return a tuple (success, error_message)
    mock_fc.set_param.return_value = (True, "")
    mock_fc.check_file_upload.return_value = FileUploadCheckStatus.NEEDS_UPLOAD
    mock_fc.upload_file_if_needed.return_value = FileUploadResult.UPLOADED
    return mock_fc


@pytest.fixture
def mock_local_filesystem() -> MagicMock:
    """Fixture providing a mock local filesystem with realistic test data."""
    mock_fs = MagicMock()
    mock_fs.file_parameters = {"test_file.param": {"PARAM1": Par(1.0), "PARAM2": Par(3.0)}}
    mock_fs.param_default_dict = ParDict()
    mock_fs.doc_dict = {}
    mock_fs.forced_parameters = {}
    mock_fs.derived_parameters = {}
    mock_fs.export_to_param = MagicMock()
    mock_fs.vehicle_components_fs.has_unsaved_changes.return_value = False
    mock_fs.get_download_files.side_effect = lambda selected: [
        pair for pair in [mock_fs.get_download_url_and_local_filename(selected)] if all(pair)
    ]
    mock_fs.get_upload_local_and_remote_filenames.return_value = ("", "")
    mock_fs.get_upload_files.side_effect = lambda selected: [
        pair for pair in [mock_fs.get_upload_local_and_remote_filenames(selected)] if all(pair)
    ]
    mock_fs.vehicle_configuration_file_size.side_effect = lambda filename: (
        1 if mock_fs.vehicle_configuration_file_exists(filename) else None
    )

    # Mock compound_params to compute first config filename based on file_parameters
    def mock_compound_params(last_filename=None, skip_default=True) -> tuple[ParDict, str | None]:
        """Mock compound_params that mimics the real behavior."""
        compound = ParDict()
        first_config_step_filename = None

        for file_name, file_params in mock_fs.file_parameters.items():
            # Skip default file if requested
            if skip_default and file_name == "00_default.param":
                continue

            # Track the first config step filename
            if first_config_step_filename is None:
                first_config_step_filename = file_name

            # Append parameters from this file (file_params could be dict or ParDict)
            if isinstance(file_params, ParDict):
                compound.append(file_params)
            else:
                # Convert dict to ParDict if needed
                for param_name, param_value in file_params.items():
                    compound[param_name] = param_value

            # Stop at the specified filename if provided
            if last_filename and file_name == last_filename:
                break

        return compound, first_config_step_filename

    mock_fs.compound_params.side_effect = mock_compound_params

    # Mock get_documentation_text_and_url method with realistic return values
    def mock_get_documentation_text_and_url(file_name: str, _doc_type: str) -> tuple[str, str]:
        """Mock implementation that returns realistic documentation text based on file patterns."""
        if file_name.startswith(("01_", "02_", "1.", "10_", "123_", "99_")):
            # Numbered files are typically mandatory (high percentage)
            return ("80% mandatory (20% optional)", f"docs/{file_name}.html")
        if file_name in (
            "optional_step.param",
            "advanced_config.param",
            "complete.param",
            "",
            "0_invalid_number.param",
            "00_default.param",
        ):
            # These files are typically optional (low percentage)
            return ("10% mandatory (90% optional)", f"docs/{file_name}.html")
        # Default case
        return ("50% mandatory (50% optional)", f"docs/{file_name}.html")

    mock_fs.get_documentation_text_and_url.side_effect = mock_get_documentation_text_and_url
    return mock_fs


@pytest.fixture
def parameter_editor(mock_flight_controller, mock_local_filesystem) -> ParameterEditor:
    """Fixture providing a properly configured ParameterEditor for behavior testing."""
    return ParameterEditor("00_default.param", mock_flight_controller, mock_local_filesystem)


def test_level_trim_warns_about_stale_values_in_other_step_without_changing_project(
    parameter_editor: ParameterEditor, mock_local_filesystem: MagicMock, tmp_path: Path
) -> None:
    """GIVEN trims in a different step, WHEN calibrated, THEN name the step without writing its file."""
    other_step = "16_accelerometer_calibration.param"
    original_step = "02_accelerometer.param"
    original = ParDict({"AHRS_TRIM_X": Par(0.0, "roll trim"), "AHRS_TRIM_Y": Par(0.0, "pitch trim")})
    original.export_to_param(str(tmp_path / other_step))
    mock_local_filesystem.file_parameters = {
        original_step: ParDict({"INS_GYRO_FILTER": Par(42.0)}),
        other_step: original,
    }

    parameter_editor.current_file = original_step
    parameter_editor.current_step_parameters = {}
    parameter_editor._flight_controller.fc_parameters = {
        "AHRS_TRIM_X": 0.01,
        "AHRS_TRIM_Y": -0.02,
        "INS_GYRO_FILTER": 90.0,
    }
    base_window = SimpleNamespace(
        download_flight_controller_parameters=MagicMock(),
        parameter_editor=parameter_editor,
        repopulate_parameter_table=MagicMock(),
    )

    stale_files = refresh_parameter_editor_after_calibration(
        base_window,
        parameter_names_to_copy={"AHRS_TRIM_X", "AHRS_TRIM_Y"},
        check_other_steps=True,
    )

    assert stale_files == [other_step]
    assert ParDict.from_file(str(tmp_path / other_step)) == original
    assert mock_local_filesystem.file_parameters[other_step] is original
    assert mock_local_filesystem.file_parameters[original_step]["INS_GYRO_FILTER"].value == 42.0
    mock_local_filesystem.export_to_param.assert_not_called()


def test_level_trim_does_not_warn_when_other_step_matches_fc(parameter_editor, mock_local_filesystem) -> None:
    """GIVEN a matching trim in another step, WHEN checking, THEN do not warn or change files."""
    original = ParDict({"AHRS_TRIM_X": Par(0.01, "original trim")})
    mock_local_filesystem.file_parameters = {"16_accelerometer_calibration.param": original}
    parameter_editor.current_file = "02_accelerometer.param"

    stale_files = parameter_editor.find_other_steps_with_stale_calibration_values({"AHRS_TRIM_X": 0.01})

    assert stale_files == []
    assert mock_local_filesystem.file_parameters["16_accelerometer_calibration.param"] is original
    mock_local_filesystem.export_to_param.assert_not_called()


def test_level_trim_does_not_warn_about_float32_rounding(parameter_editor, mock_local_filesystem) -> None:
    """MAVLink float32 round-off must not make an equivalent saved trim look stale."""
    original = ParDict({"AHRS_TRIM_X": Par(0.01, "original trim")})
    mock_local_filesystem.file_parameters = {"16_accelerometer_calibration.param": original}
    parameter_editor.current_file = "02_accelerometer.param"

    stale_files = parameter_editor.find_other_steps_with_stale_calibration_values({"AHRS_TRIM_X": 0.009999999776482582})

    assert stale_files == []
    assert mock_local_filesystem.file_parameters["16_accelerometer_calibration.param"] is original
    mock_local_filesystem.export_to_param.assert_not_called()


@pytest.mark.parametrize(
    ("firmware_version", "expected"),
    [
        ("4.6.3", False),
        ("4.6.99", False),
        ("4.7.0", True),
        ("4.7.2", True),
        ("4.10.0", True),
        ("5.0.0", True),
        ("", False),
        ("unknown", False),
    ],
)
def test_presence_checks_require_connected_firmware_at_least_4_7(
    parameter_editor: ParameterEditor, mock_flight_controller: MagicMock, firmware_version: str, expected: bool
) -> None:
    """GIVEN connected firmware, WHEN deciding to probe N/A rows, THEN require version 4.7 or newer."""
    mock_flight_controller.info = SimpleNamespace(flight_sw_version=firmware_version)

    assert parameter_editor.supports_fc_parameter_presence_check is expected


@pytest.mark.parametrize("link_connected", [False, True])
def test_presence_checks_are_skipped_without_a_connected_parameter_snapshot(
    parameter_editor: ParameterEditor, mock_flight_controller: MagicMock, link_connected: bool
) -> None:
    """GIVEN no link or downloaded values, WHEN deciding to probe, THEN skip even with cached version 4.7."""
    mock_flight_controller.info = SimpleNamespace(flight_sw_version="4.7.0")
    if link_connected:
        mock_flight_controller.fc_parameters = {}
    else:
        mock_flight_controller.master = None

    assert parameter_editor.supports_fc_parameter_presence_check is False


def test_rebuild_current_step_after_fc_parameter_update_reuses_step_processing(parameter_editor: ParameterEditor) -> None:
    """Direct FC reads must refresh conditional and derived step data before rendering."""
    expected = ([("Configuration error", "bad expression")], [("Configuration info", "value refreshed")])
    with patch.object(parameter_editor, "_repopulate_configuration_step_parameters", return_value=expected) as rebuild:
        assert parameter_editor.rebuild_current_step_parameters() == expected

    rebuild.assert_called_once_with()


@pytest.mark.parametrize(
    ("file_type", "unsaved_type", "warning_expected"),
    [
        pytest.param(35.0, "5", False, id="unsaved PWM type clears the warning"),
        pytest.param(5.0, "35", True, id="unsaved non-PWM type gives the warning"),
    ],
)
def test_pwm_rangefinder_warning_uses_the_unsaved_rangefinder_type(
    parameter_editor: ParameterEditor,
    mock_local_filesystem: MagicMock,
    file_type: float,
    unsaved_type: str,
    warning_expected: bool,
) -> None:
    """
    The PWM Rangefinder warning checks the value the user sees, not the saved one.

    GIVEN: A PWM Rangefinder and an unsaved edit of RNGFND1_TYPE in the current step
    WHEN: The step is rebuilt after a component change
    THEN: The warning follows the edited value
    """
    filename = "test_file.param"
    mock_local_filesystem.get_component.return_value = "Rangefinder"
    mock_local_filesystem.configuration_steps = {}
    mock_local_filesystem.file_parameters[filename] = ParDict({"RNGFND1_TYPE": Par(file_type)})
    parameter_editor._config_step_processor.variables = {
        "vehicle_components": {"Rangefinder": {"FC Connection": {"Type": "PWM", "Protocol": "PWM"}}}
    }
    parameter_editor.current_file = filename
    parameter_editor.rebuild_current_step_parameters()
    parameter_editor.current_step_parameters["RNGFND1_TYPE"].set_new_value(unsaved_type, ignore_out_of_range=True)
    parameter_editor._step_ui_messages = (set(), set())  # report messages again, as if the step was just opened

    parameter_editor.rebuild_current_step_parameters()
    infos = parameter_editor.new_final_row_infos()

    assert parameter_editor.current_step_parameters["RNGFND1_TYPE"].get_new_value() == float(unsaved_type)
    assert any(title == "Rangefinder Configuration Warning" for title, _message in infos) is warning_expected


def test_temporary_step_can_use_a_different_sensor_type(
    parameter_editor: ParameterEditor, mock_local_filesystem: MagicMock
) -> None:
    """GIVEN a PWM component, WHEN another step disables the sensor for a test, THEN no component warning is shown."""
    filename = "10_test.param"
    mock_local_filesystem.get_component.return_value = None
    mock_local_filesystem.configuration_steps = {}
    mock_local_filesystem.file_parameters[filename] = ParDict({"RNGFND1_TYPE": Par(0)})
    parameter_editor._config_step_processor.variables = {
        "vehicle_components": {"Rangefinder": {"FC Connection": {"Type": "PWM", "Protocol": "PWM"}}}
    }
    parameter_editor.current_file = filename

    parameter_editor.rebuild_current_step_parameters()

    assert not parameter_editor.new_final_row_infos()


def test_hidden_file_parameter_is_probed_even_when_a_step_rule_deleted_its_row(
    parameter_editor: ParameterEditor, mock_local_filesystem: MagicMock, mock_flight_controller: MagicMock
) -> None:
    """
    Hidden parameters survive rules based on the incomplete bulk download.

    GIVEN: A step deletes a saved parameter when it is missing from the FC cache.
    WHEN: A direct read discovers that parameter and the step is rebuilt.
    THEN: It is a probe candidate and its row returns with its live FC value.
    """
    filename = "test_file.param"
    mock_local_filesystem.configuration_steps = {
        filename: {"delete_parameters": {"HIDDEN": {"if": "'HIDDEN' not in fc_parameters"}}}
    }
    mock_local_filesystem.file_parameters[filename] = ParDict({"HIDDEN": Par(2.0)})
    mock_local_filesystem.compute_forced_and_derived_parameters.return_value = ("", "")
    rules = ConfigurationSteps.__new__(ConfigurationSteps)
    mock_local_filesystem.compute_deletions.side_effect = rules.compute_deletions
    mock_flight_controller.fc_parameters = {"OTHER": 1.0}
    parameter_editor._config_step_processor.variables = {}
    parameter_editor.current_file = filename
    parameter_editor.rebuild_current_step_parameters()
    assert "HIDDEN" not in parameter_editor.current_step_parameters

    assert "HIDDEN" in parameter_editor.get_fc_parameter_presence_candidates()
    mock_flight_controller.fc_parameters["HIDDEN"] = 7.0
    parameter_editor.rebuild_current_step_parameters()

    assert parameter_editor.current_step_parameters["HIDDEN"].fc_value_as_string == "7"
    assert "HIDDEN" not in parameter_editor.get_fc_parameter_presence_candidates()


def test_conditionally_declared_parameters_can_be_discovered_before_their_rows_exist(
    parameter_editor: ParameterEditor, mock_local_filesystem: MagicMock
) -> None:
    """
    Probe declarations as well as rendered rows.

    GIVEN: FC-dependent add and derived rules have not produced rows yet.
    WHEN: The editor selects parameter names for direct reads.
    THEN: Both declarations are checked, and cached FC values are omitted.
    """
    parameter_editor.current_file = "test_file.param"
    parameter_editor.current_step_parameters = {}
    mock_local_filesystem.configuration_steps = {
        parameter_editor.current_file: {
            "add_parameters": {"NEW_GAIN": {"if": "'NEW_GAIN' in fc_parameters"}},
            "derived_parameters": {"NEW_LIMIT": {"if": "'NEW_LIMIT' in fc_parameters", "New Value": 2}},
        }
    }

    assert parameter_editor.get_fc_parameter_presence_candidates() == {"NEW_GAIN", "NEW_LIMIT"}


def test_copied_fc_values_remain_dirty_after_presence_results_rebuild_the_step(
    parameter_editor: ParameterEditor, mock_local_filesystem: MagicMock, mock_flight_controller: MagicMock
) -> None:
    """GIVEN YES to copying FC values, WHEN a probe rebuilds the step, THEN retain the copied value for save and upload."""
    filename = "test_file.param"
    mock_local_filesystem.configuration_steps = {}
    mock_local_filesystem.file_parameters[filename] = ParDict({"PARAM1": Par(1.0), "ABSENT": Par(2.0)})
    mock_local_filesystem.auto_changed_by.return_value = "Autotune"
    mock_flight_controller.fc_parameters = {"PARAM1": 9.0}
    parameter_editor.current_file = filename
    parameter_editor.rebuild_current_step_parameters()

    assert parameter_editor.handle_copy_fc_values_workflow(filename, MagicMock(return_value=True), MagicMock()) is True
    parameter_editor.current_step_parameters["PARAM1"].set_change_reason("Keep completed autotune")
    parameter_editor.rebuild_current_step_parameters()

    copied = parameter_editor.current_step_parameters["PARAM1"]
    assert copied.get_new_value() == 9.0
    assert copied.change_reason == "Keep completed autotune"
    assert copied.is_dirty
    assert parameter_editor.get_parameters_as_par_dict()["PARAM1"].value == 9.0
    assert mock_local_filesystem.file_parameters[filename]["PARAM1"].value == 1.0


def test_unsaved_edit_of_a_renamed_row_follows_the_next_connection_rename(
    parameter_editor: ParameterEditor, mock_local_filesystem: MagicMock
) -> None:
    """
    GIVEN an unsaved edit to a row renamed for SERIAL4.

    WHEN the component's connection changes to SERIAL5 and the step is rebuilt
    THEN the edit moves to the SERIAL5 row and nothing is left under the old names.
    """
    filename = "test_file.param"
    mock_local_filesystem.configuration_steps = {filename: {"rename_connection": "vehicle_components['GNSS']['Type']"}}
    mock_local_filesystem.file_parameters[filename] = ParDict({"SERIAL3_BAUD": Par(57.0)})
    mock_local_filesystem.compute_forced_and_derived_parameters.return_value = ("", "")
    components = {"GNSS": {"Type": "SERIAL4"}}
    parameter_editor._config_step_processor.variables = {"vehicle_components": components}
    parameter_editor.current_file = filename
    parameter_editor.rebuild_current_step_parameters()
    parameter_editor.current_step_parameters["SERIAL4_BAUD"].set_new_value("115")

    components["GNSS"]["Type"] = "SERIAL5"
    parameter_editor.rebuild_current_step_parameters()

    assert set(parameter_editor.current_step_parameters) == {"SERIAL5_BAUD"}
    assert parameter_editor.current_step_parameters["SERIAL5_BAUD"].get_new_value() == 115.0


def _connection_step(  # pylint: disable=too-many-arguments
    parameter_editor: ParameterEditor,
    mock_local_filesystem: MagicMock,
    mock_flight_controller: MagicMock,
    rows: dict[str, Par],
    *,
    fc_parameters: dict[str, float],
    connection: str = "SERIAL3",
) -> dict:
    """Load a step whose rows follow the GNSS connection; return the live component dict."""
    filename = "test_file.param"
    components = {"GNSS": {"Type": connection}}
    mock_local_filesystem.configuration_steps = {filename: {"rename_connection": "vehicle_components['GNSS']['Type']"}}
    mock_local_filesystem.file_parameters[filename] = ParDict(rows)
    mock_local_filesystem.compute_forced_and_derived_parameters.return_value = ("", "")
    mock_local_filesystem.vehicle_components_fs.data = {"Components": components}
    mock_flight_controller.fc_parameters = dict(fc_parameters)
    parameter_editor._config_step_processor.variables = {"vehicle_components": components}
    parameter_editor.current_file = filename
    parameter_editor.rebuild_current_step_parameters()
    return components


def test_user_added_row_named_like_a_renamed_file_row_keeps_its_own_edit_across_rebuilds(
    parameter_editor: ParameterEditor, mock_local_filesystem: MagicMock, mock_flight_controller: MagicMock
) -> None:
    """
    GIVEN the file's SERIAL3_PROTOCOL row was renamed to SERIAL4_PROTOCOL and the user re-added SERIAL3_PROTOCOL as disabled.

    WHEN the step is rebuilt again
    THEN the disabled value stays on the added SERIAL3_PROTOCOL row and the renamed row keeps its own value.
    """
    fc = {"SERIAL3_PROTOCOL": 2.0, "SERIAL4_PROTOCOL": 2.0}
    components = _connection_step(
        parameter_editor, mock_local_filesystem, mock_flight_controller, {"SERIAL3_PROTOCOL": Par(5.0)}, fc_parameters=fc
    )
    components["GNSS"]["Type"] = "SERIAL4"
    parameter_editor.rebuild_current_step_parameters()
    parameter_editor.add_parameter_to_current_file("SERIAL3_PROTOCOL")
    parameter_editor.update_parameter_value("SERIAL3_PROTOCOL", "-1")

    parameter_editor.rebuild_current_step_parameters()

    rows = parameter_editor.current_step_parameters
    assert rows["SERIAL3_PROTOCOL"].get_new_value() == -1.0
    assert rows["SERIAL4_PROTOCOL"].get_new_value() == 5.0


def test_connection_change_is_reported_only_when_the_step_follows_a_connection_that_changes(
    parameter_editor: ParameterEditor, mock_local_filesystem: MagicMock, mock_flight_controller: MagicMock
) -> None:
    """GIVEN a step bound to a component connection, WHEN other components are proposed, THEN only a new connection counts."""
    _connection_step(parameter_editor, mock_local_filesystem, mock_flight_controller, {}, fc_parameters={})

    change = parameter_editor.preview_connection_change({"GNSS": {"Type": "SERIAL4"}})
    assert change is not None
    assert (change.old, change.new) == ("SERIAL3", "SERIAL4")
    assert parameter_editor.preview_connection_change({"GNSS": {"Type": "SERIAL3"}}) is None
    mock_local_filesystem.vehicle_components_fs.data = None
    assert parameter_editor.preview_connection_change({"GNSS": {"Type": "SERIAL4"}}) is None
    mock_local_filesystem.vehicle_components_fs.data = {"Components": {"GNSS": {"Type": "SERIAL3"}}}
    mock_local_filesystem.configuration_steps = {parameter_editor.current_file: {}}
    assert parameter_editor.preview_connection_change({"GNSS": {"Type": "SERIAL4"}}) is None


@pytest.mark.parametrize(
    ("rows", "proposed", "expected"),
    [
        ({"SERIAL3_BAUD": Par(57.0)}, "SERIAL4", True),
        ({"BATT_MONITOR": Par(4.0)}, "SERIAL4", False),
        ({}, "SERIAL4", False),
    ],
)
def test_connection_change_renames_only_when_saved_rows_follow_the_connection(  # pylint: disable=too-many-arguments,too-many-positional-arguments
    parameter_editor: ParameterEditor,
    mock_local_filesystem: MagicMock,
    mock_flight_controller: MagicMock,
    rows: dict[str, Par],
    proposed: str,
    expected: bool,
) -> None:
    """GIVEN saved rows, WHEN another connection is proposed, THEN renaming is reported only if a row would be renamed."""
    _connection_step(parameter_editor, mock_local_filesystem, mock_flight_controller, rows, fc_parameters={})

    change = parameter_editor.preview_connection_change({"GNSS": {"Type": proposed}})
    assert change is not None
    assert change.will_rename is expected


def test_returning_to_the_saved_connection_renames_the_rows_that_were_moved(
    parameter_editor: ParameterEditor, mock_local_filesystem: MagicMock, mock_flight_controller: MagicMock
) -> None:
    """GIVEN rows moved to SERIAL4, WHEN SERIAL3 is proposed again, THEN the move back counts as a rename."""
    components = _connection_step(
        parameter_editor, mock_local_filesystem, mock_flight_controller, {"SERIAL3_BAUD": Par(57.0)}, fc_parameters={}
    )
    components["GNSS"]["Type"] = "SERIAL4"
    parameter_editor.rebuild_current_step_parameters()

    change = parameter_editor.preview_connection_change({"GNSS": {"Type": "SERIAL3"}})
    assert change is not None
    assert change.will_rename


def test_connection_change_with_an_unevaluable_expression_does_not_rename(
    parameter_editor: ParameterEditor, mock_local_filesystem: MagicMock, mock_flight_controller: MagicMock
) -> None:
    """GIVEN components lacking the connection, WHEN renaming is predicted, THEN no rename is reported."""
    _connection_step(
        parameter_editor, mock_local_filesystem, mock_flight_controller, {"SERIAL3_BAUD": Par(57.0)}, fc_parameters={}
    )

    assert parameter_editor.preview_connection_change({"GNSS": {}}) is None


def test_connection_conflicts_name_the_rows_that_would_land_on_existing_parameters(
    parameter_editor: ParameterEditor, mock_local_filesystem: MagicMock, mock_flight_controller: MagicMock
) -> None:
    """GIVEN rows for SERIAL3, WHEN the user adds a SERIAL4 row, THEN moving to SERIAL4 reports the blocked rename."""
    rows = {"SERIAL3_BAUD": Par(57.0), "SERIAL3_OPTIONS": Par(0.0)}
    _connection_step(
        parameter_editor, mock_local_filesystem, mock_flight_controller, rows, fc_parameters={"SERIAL4_BAUD": 115.0}
    )
    proposed = {"GNSS": {"Type": "SERIAL4"}}
    change = parameter_editor.preview_connection_change(proposed)
    assert change is not None
    assert not change.conflicts

    parameter_editor.add_parameter_to_current_file("SERIAL4_BAUD")

    change = parameter_editor.preview_connection_change(proposed)
    assert change is not None
    assert change.conflicts == (("SERIAL3_BAUD", "SERIAL4_BAUD"),)


def test_serial_protocol_snapshot_copies_value_and_reason_of_a_serial_port_row_only(
    parameter_editor: ParameterEditor, mock_local_filesystem: MagicMock, mock_flight_controller: MagicMock
) -> None:
    """GIVEN an edited SERIAL3_PROTOCOL row, WHEN snapshotted, THEN its pending value and reason are copied."""
    rows = {"SERIAL3_PROTOCOL": Par(5.0, "GPS"), "CAN1_PROTOCOL": Par(1.0)}
    _connection_step(parameter_editor, mock_local_filesystem, mock_flight_controller, rows, fc_parameters={})
    parameter_editor.update_parameter_value("SERIAL3_PROTOCOL", "2")
    parameter_editor.current_step_parameters["SERIAL3_PROTOCOL"].set_change_reason("Telemetry")

    snapshot = parameter_editor.serial_protocol_snapshot("SERIAL3")

    assert snapshot == Par(2.0, "Telemetry")
    assert parameter_editor.serial_protocol_snapshot("SERIAL4") is None
    assert parameter_editor.serial_protocol_snapshot("CAN1") is None


@pytest.mark.parametrize(
    ("doc_dict", "fc_parameters", "expected"),
    [
        ({}, {"SERIAL3_PROTOCOL": 5.0}, True),
        ({"SERIAL3_PROTOCOL": {"ReadOnly": True}}, {"SERIAL3_PROTOCOL": 5.0}, False),
        ({}, {"SERIAL4_PROTOCOL": 5.0}, False),
        ({}, {}, True),
    ],
)
def test_serial_protocol_disable_uses_the_documentation_and_the_connected_firmware(  # pylint: disable=too-many-arguments,too-many-positional-arguments
    parameter_editor: ParameterEditor,
    mock_local_filesystem: MagicMock,
    mock_flight_controller: MagicMock,
    doc_dict: dict,
    fc_parameters: dict[str, float],
    expected: bool,
) -> None:
    """GIVEN an existing SERIAL3_PROTOCOL row, WHEN disabling is considered, THEN docs and firmware values decide."""
    _connection_step(
        parameter_editor, mock_local_filesystem, mock_flight_controller, {"SERIAL3_PROTOCOL": Par(5.0)}, fc_parameters={}
    )
    mock_local_filesystem.doc_dict = doc_dict
    mock_flight_controller.fc_parameters = fc_parameters
    mock_flight_controller.master = None if not fc_parameters else MagicMock()

    assert parameter_editor.can_disable_serial_protocol("SERIAL3") is expected


def test_serial_protocol_disable_is_refused_when_the_link_is_up_but_values_were_not_downloaded(
    parameter_editor: ParameterEditor, mock_local_filesystem: MagicMock, mock_flight_controller: MagicMock
) -> None:
    """GIVEN a connected link without parameters, WHEN disabling is considered, THEN refuse even if the docs know it."""
    _connection_step(
        parameter_editor, mock_local_filesystem, mock_flight_controller, {"SERIAL3_PROTOCOL": Par(5.0)}, fc_parameters={}
    )
    mock_local_filesystem.doc_dict = {"SERIAL3_PROTOCOL": {}}
    mock_flight_controller.master = MagicMock()

    assert parameter_editor.can_disable_serial_protocol("SERIAL3") is False


def test_serial_protocol_disable_requires_an_existing_row_when_nothing_else_knows_the_parameter(
    parameter_editor: ParameterEditor, mock_local_filesystem: MagicMock, mock_flight_controller: MagicMock
) -> None:
    """GIVEN an offline step without SERIAL3_PROTOCOL and no docs for it, WHEN disabling is considered, THEN refuse."""
    _connection_step(
        parameter_editor, mock_local_filesystem, mock_flight_controller, {"SERIAL3_BAUD": Par(57.0)}, fc_parameters={}
    )
    mock_local_filesystem.doc_dict = {}
    mock_flight_controller.master = None

    assert parameter_editor.can_disable_serial_protocol("SERIAL3") is False


def test_steps_without_a_connection_rule_never_rename_even_while_rows_are_renamed(
    parameter_editor: ParameterEditor, mock_local_filesystem: MagicMock, mock_flight_controller: MagicMock
) -> None:
    """GIVEN a step with no rename_connection but a leftover rename mapping, WHEN components change, THEN nothing renames."""
    _connection_step(
        parameter_editor, mock_local_filesystem, mock_flight_controller, {"SERIAL3_BAUD": Par(57.0)}, fc_parameters={}
    )
    mock_local_filesystem.configuration_steps = {parameter_editor.current_file: {}}
    parameter_editor._connection_renames = {"SERIAL3_BAUD": "SERIAL4_BAUD"}

    assert parameter_editor.preview_connection_change({"GNSS": {"Type": "SERIAL4"}}) is None


def test_user_added_and_deleted_rows_survive_a_rebuild_until_the_file_is_saved(
    parameter_editor: ParameterEditor, mock_local_filesystem: MagicMock, mock_flight_controller: MagicMock
) -> None:
    """
    GIVEN the user added one parameter and deleted another.

    WHEN the step is rebuilt after a component change
    THEN the addition and the deletion are still in effect.
    """
    filename = "test_file.param"
    mock_local_filesystem.configuration_steps = {}
    mock_local_filesystem.file_parameters[filename] = ParDict({"KEPT": Par(1.0), "DROPPED": Par(2.0)})
    mock_flight_controller.fc_parameters = {"KEPT": 1.0, "DROPPED": 2.0, "EXTRA": 3.0}
    parameter_editor.current_file = filename
    parameter_editor.rebuild_current_step_parameters()
    parameter_editor.delete_parameter_from_current_file("DROPPED")
    parameter_editor.add_parameter_to_current_file("EXTRA")

    parameter_editor.rebuild_current_step_parameters()

    assert set(parameter_editor.current_step_parameters) == {"KEPT", "EXTRA"}


def test_unsaved_bitmask_edit_and_reason_survive_a_rebuild(parameter_editor: ParameterEditor) -> None:
    """GIVEN an unsaved bitmask edit with a reason, WHEN the step is rebuilt, THEN the edit and reason are restored."""
    original = ArduPilotParameter("FLAGS", Par(1.0), metadata={"Bitmask": {0: "Option 1", 1: "Option 2"}})
    original.set_new_value("3")
    original.set_change_reason("Enable both options")
    rebuilt = ArduPilotParameter("FLAGS", Par(1.0), metadata={"Bitmask": {0: "Option 1", 1: "Option 2"}})
    parameter_editor.current_step_parameters = {"FLAGS": rebuilt}

    parameter_editor._restore_unsaved_parameter_edits({"FLAGS": original})  # pylint: disable=protected-access

    assert rebuilt.get_new_value() == 3.0
    assert rebuilt.change_reason == "Enable both options"
    assert rebuilt.is_dirty


@pytest.mark.parametrize("computed_kind", ["forced_parameters", "derived_parameters"])
def test_presence_rebuild_preserves_manual_edits_and_refreshes_the_underlying_computed_value(
    parameter_editor: ParameterEditor,
    mock_local_filesystem: MagicMock,
    computed_kind: str,
) -> None:
    """GIVEN an unsaved manual override, WHEN FC-dependent values change, THEN retain edits and refresh the revert target."""
    filename = "test_file.param"
    parameter_editor.current_file = filename
    mock_local_filesystem.configuration_steps = {}
    computed = {filename: ParDict({"PARAM1": Par(3.0)})}
    setattr(mock_local_filesystem, computed_kind, computed)
    parameter_editor.rebuild_current_step_parameters()
    original = parameter_editor.current_step_parameters["PARAM1"]
    original.set_manual_override(enabled=True)
    original.set_new_value("9")
    original.set_change_reason("Measured on this vehicle")
    computed[filename]["PARAM1"] = Par(5.0)

    parameter_editor.rebuild_current_step_parameters()

    refreshed = parameter_editor.current_step_parameters["PARAM1"]
    assert refreshed.is_manual_override
    assert refreshed.get_new_value() == 9.0
    assert refreshed.change_reason == "Measured on this vehicle"
    assert refreshed.change_reason_for_file.count("@manual_override") == 1
    assert refreshed.is_dirty
    refreshed.set_manual_override(enabled=False)
    assert refreshed.get_new_value() == 5.0


@pytest.mark.parametrize("warn_initially", [False, True])
def test_presence_rebuild_shows_only_new_step_warnings(
    parameter_editor: ParameterEditor,
    mock_local_filesystem: MagicMock,
    mock_flight_controller: MagicMock,
    warn_initially: bool,
) -> None:
    """GIVEN step messages already shown, WHEN probes rebuild repeatedly, THEN show each new warning only once."""
    filename = "test_file.param"
    mock_local_filesystem.configuration_steps = {}
    mock_local_filesystem.file_parameters[filename] = ParDict({"RC_OPTIONS": Par(512.0), "ABSENT": Par(1.0)})
    mock_flight_controller.fc_parameters = {"RC_OPTIONS": 512.0 if warn_initially else 0.0}
    show_info = MagicMock()
    with (
        patch.object(parameter_editor, "_handle_file_jump_workflow", return_value=filename),
        patch.object(parameter_editor, "_download_files_for_step"),
    ):
        parameter_editor.handle_param_file_change_workflow(
            filename,
            forced=True,
            gui_complexity="normal",
            auto_open_documentation=False,
            handle_imu_temp_cal=MagicMock(),
            handle_copy_fc_values=MagicMock(return_value=False),
            handle_upload_file=MagicMock(return_value=True),
            ask_confirmation=MagicMock(),
            show_error=MagicMock(),
            show_info=show_info,
        )
    assert show_info.call_count == int(warn_initially)
    mock_flight_controller.fc_parameters["RC_OPTIONS"] = 512.0

    errors, infos = parameter_editor.rebuild_current_step_parameters()

    assert errors == []
    assert len(infos) == int(not warn_initially)
    assert parameter_editor.rebuild_current_step_parameters() == ([], [])


@pytest.fixture
def step_with_absent_candidate(
    parameter_editor: ParameterEditor, mock_local_filesystem: MagicMock, mock_flight_controller: MagicMock
) -> ParameterEditor:
    """Provide a loaded step whose file holds PARAM1 (on the FC) and ABSENT (not on the FC)."""
    mock_local_filesystem.configuration_steps = {}
    mock_local_filesystem.file_parameters["test_file.param"] = ParDict({"PARAM1": Par(1.0), "ABSENT": Par(2.0)})
    mock_flight_controller.fc_parameters = {"PARAM1": 1.0}
    parameter_editor.current_file = "test_file.param"
    parameter_editor.rebuild_current_step_parameters()
    return parameter_editor


def test_parameters_reported_absent_are_removed_from_the_step_and_from_the_saved_file(
    step_with_absent_candidate: ParameterEditor, mock_local_filesystem: MagicMock
) -> None:
    """
    Absent parameters leave the file, not only the table.

    GIVEN: The firmware reports ABSENT as non-existent.
    WHEN: The step is rebuilt and the user agrees to save.
    THEN: The row is gone, the save prompt is offered, and the written file lacks ABSENT.
    """
    editor = step_with_absent_candidate
    assert "ABSENT" in editor.current_step_parameters

    editor.rebuild_current_step_parameters({"ABSENT"})

    assert list(editor.current_step_parameters) == ["PARAM1"]
    assert (
        editor.handle_write_changes_workflow(
            annotate_params_into_files=False, ask_user_confirmation=MagicMock(return_value=True)
        )
        is True
    )
    written = mock_local_filesystem.export_to_param.call_args.args[0]
    assert list(written) == ["PARAM1"]
    assert list(mock_local_filesystem.file_parameters["test_file.param"]) == ["PARAM1"]


def test_a_name_that_is_not_in_the_step_does_not_create_unsaved_changes(step_with_absent_candidate: ParameterEditor) -> None:
    """GIVEN a probed name without a row, WHEN it is reported absent, THEN no save prompt is raised."""
    editor = step_with_absent_candidate
    ask = MagicMock(return_value=True)

    editor.rebuild_current_step_parameters({"NEVER_IN_THIS_STEP"})

    assert editor.handle_write_changes_workflow(annotate_params_into_files=False, ask_user_confirmation=ask) is False
    ask.assert_not_called()


def test_quick_tune_values_survive_the_save_and_upload_after_scripting_reboots(
    parameter_editor: ParameterEditor, mock_local_filesystem: MagicMock, mock_flight_controller: MagicMock, tmp_path: Path
) -> None:
    """
    Preserve the Quick Tune settings through the reboot that makes them available.

    GIVEN: The Quick Tune file enables scripting and the controller reports its script parameters absent.
    WHEN: The user saves before uploading the step.
    THEN: The saved file keeps the script parameters and the upload sends them after reboot.
    """
    filename = "33_quick_tune_setup.param"
    template = (
        Path(__file__).resolve().parents[1]
        / "ardupilot_methodic_configurator/vehicle_templates/ArduCopter/empty_4.5.x"
        / filename
    )
    expected = ParDict.from_file(str(template))
    expected_values = {name: par.value for name, par in expected.items()}
    script_names = {name for name in expected if name.startswith("QUIK_")}
    parameter_editor.current_file = filename
    mock_local_filesystem.vehicle_dir = str(tmp_path)
    mock_local_filesystem.file_parameters = {filename: expected}
    mock_local_filesystem.configuration_steps = {}
    mock_local_filesystem.doc_dict = {"SCR_ENABLE": {"RebootRequired": True}}
    mock_flight_controller.fc_parameters = {"SCR_ENABLE": 0.0}
    writes: list[str] = []

    def set_parameter(name: str, value: float) -> tuple[bool, str]:
        writes.append(name)
        if name in mock_flight_controller.fc_parameters:
            mock_flight_controller.fc_parameters[name] = value
        return True, ""

    def reboot(*_args: object) -> None:
        writes.append("reboot")
        mock_flight_controller.fc_parameters.update(dict.fromkeys(script_names, 0.0))

    mock_flight_controller.set_param.side_effect = set_parameter
    mock_flight_controller.reset_and_reconnect.side_effect = reboot
    mock_flight_controller.download_params.side_effect = lambda *_args, **_kwargs: (
        mock_flight_controller.fc_parameters,
        ParDict(),
    )

    parameter_editor.rebuild_current_step_parameters(script_names)
    assert parameter_editor.handle_write_changes_workflow(
        annotate_params_into_files=True, ask_user_confirmation=MagicMock(return_value=True)
    )
    saved = mock_local_filesystem.export_to_param.call_args.args[0]
    assert {name: par.value for name, par in saved.items()} == expected_values

    show_error = MagicMock()
    assert parameter_editor.upload_selected_params_workflow(
        parameter_editor.get_parameters_as_par_dict(),
        ask_confirmation=MagicMock(return_value=True),
        ask_retry_cancel=MagicMock(return_value=False),
        show_error=show_error,
    )
    assert writes[:2] == ["SCR_ENABLE", "reboot"]
    assert set(writes[2:]) == script_names
    assert mock_flight_controller.fc_parameters == expected_values
    show_error.assert_not_called()


@pytest.mark.parametrize(
    ("filename", "script", "fc_parameters"),
    [
        ("33_quick_tune_setup.param", "VTOL-quicktune.lua", {"SCR_ENABLE": 1.0}),
        ("35_inflight_magnetometer_fit_setup.param", "copter-magfit-helper.lua", {"SCR_ENABLE": 1.0, "QUIK_ENABLE": 0.0}),
    ],
)
def test_user_can_save_script_settings_when_scripting_is_already_enabled(  # pylint: disable=too-many-arguments,too-many-positional-arguments
    parameter_editor: ParameterEditor,
    mock_local_filesystem: MagicMock,
    mock_flight_controller: MagicMock,
    filename: str,
    script: str,
    fc_parameters: dict[str, float],
) -> None:
    """
    Preserve settings for a script whose parameters have yet to appear on the controller.

    GIVEN: Scripting is already enabled and the step configures a Lua upload.
    WHEN: The controller reports the script parameters absent and the user saves the step.
    THEN: The file keeps all the template values.
    """
    template = (
        Path(__file__).resolve().parents[1]
        / "ardupilot_methodic_configurator/vehicle_templates/ArduCopter/empty_4.5.x"
        / filename
    )
    expected = ParDict.from_file(str(template))
    expected_values = {name: par.value for name, par in expected.items()}
    parameter_editor.current_file = filename
    mock_local_filesystem.file_parameters = {filename: expected}
    mock_local_filesystem.configuration_steps = {}
    mock_local_filesystem.get_upload_local_and_remote_filenames.return_value = (script, f"/APM/Scripts/{script}")
    mock_flight_controller.fc_parameters = fc_parameters

    parameter_editor.rebuild_current_step_parameters(expected.keys() - fc_parameters.keys())

    assert parameter_editor.handle_write_changes_workflow(
        annotate_params_into_files=True, ask_user_confirmation=MagicMock(return_value=True)
    )
    saved = mock_local_filesystem.export_to_param.call_args.args[0]
    assert {name: par.value for name, par in saved.items()} == expected_values


@pytest.mark.parametrize(
    ("script", "expects_reset_prompt"),
    [
        ("VTOL-quicktune.lua", True),
        ("", False),
    ],
)
def test_upload_asks_to_reset_for_absent_script_parameters_when_scripting_is_already_enabled(
    parameter_editor: ParameterEditor,
    mock_local_filesystem: MagicMock,
    mock_flight_controller: MagicMock,
    script: str,
    expects_reset_prompt: bool,
) -> None:
    """
    Ask for a reset when a newly uploaded script's parameter is absent but scripting is already enabled.

    GIVEN: SCR_ENABLE is already 1 on the controller and QUIK_ENABLE is absent from it
    WHEN: The user uploads the step, with or without the quicktune Lua script
    THEN: A script upload asks for a reset listing QUIK_ENABLE, and QUIK_ENABLE is never written to the controller
    """
    parameter_editor.current_file = "33_quick_tune_setup.param"
    mock_local_filesystem.configuration_steps = {}
    mock_local_filesystem.get_upload_local_and_remote_filenames.return_value = (
        (script, f"/APM/Scripts/{script}") if script else ("", "")
    )
    mock_local_filesystem.doc_dict = {
        "SCR_ENABLE": {"RebootRequired": False},
        "QUIK_ENABLE": {"RebootRequired": False},
    }
    mock_flight_controller.fc_parameters = {"SCR_ENABLE": 1.0}
    parameter_editor._parameters_absent_from_firmware = {"QUIK_ENABLE"}
    parameter_editor._reset_and_reconnect_flight_controller = MagicMock(return_value=None)
    selected_params = {"SCR_ENABLE": Par(1.0, ""), "QUIK_ENABLE": Par(1.0, "")}
    ask_confirmation = MagicMock(return_value=True)

    reset_happened, uploaded_params, reset_succeeded = parameter_editor.upload_parameters_that_require_reset_workflow(
        selected_params, ask_confirmation, MagicMock()
    )

    assert reset_succeeded is True
    assert "QUIK_ENABLE" not in uploaded_params
    mock_flight_controller.set_param.assert_not_called()
    assert ask_confirmation.called is expects_reset_prompt
    assert reset_happened is expects_reset_prompt
    if expects_reset_prompt:
        assert "QUIK_ENABLE" in ask_confirmation.call_args.args[1]


def test_serial_port_protocol_and_baud_rate_are_both_uploaded_before_the_reset(
    parameter_editor: ParameterEditor,
    mock_local_filesystem: MagicMock,
    mock_flight_controller: MagicMock,
) -> None:
    """
    One reset is enough to apply a new serial port protocol and baud rate.

    GIVEN: A step that changes a port's protocol, flagged as RebootRequired, and its baud rate, which has no such flag
    WHEN: The user uploads the step
    THEN: Both are written before the flight controller is reset, so the port opens at the new baud rate
    """
    mock_local_filesystem.doc_dict = {
        "SERIAL2_PROTOCOL": {"RebootRequired": True},
        "SERIAL2_BAUD": {"RebootRequired": False},
    }
    mock_flight_controller.fc_parameters = {"SERIAL2_PROTOCOL": 23.0, "SERIAL2_BAUD": 57.0}
    events: list[str] = []
    mock_flight_controller.set_param.side_effect = lambda name, _value: (events.append(name), (True, ""))[1]
    parameter_editor._reset_and_reconnect_flight_controller = MagicMock(
        side_effect=lambda *_args, **_kwargs: events.append("reset")
    )

    reset_happened, uploaded_params, reset_succeeded = parameter_editor.upload_parameters_that_require_reset_workflow(
        {"SERIAL2_BAUD": Par(460.0, ""), "SERIAL2_PROTOCOL": Par(2.0, "")}, MagicMock(), MagicMock()
    )

    assert reset_happened is True
    assert reset_succeeded is True
    assert uploaded_params == {"SERIAL2_PROTOCOL", "SERIAL2_BAUD"}
    assert events == ["SERIAL2_BAUD", "SERIAL2_PROTOCOL", "reset"]


@pytest.mark.parametrize(
    ("rate_after_boot", "expected_baud_writes"),
    [(115.0, [57.0, 57.0]), (57.0, [57.0])],
    ids=["firmware-replaces-rate-at-boot", "firmware-keeps-rate"],
)
def test_baud_rate_replaced_by_the_firmware_at_boot_is_written_again(
    parameter_editor: ParameterEditor,
    mock_local_filesystem: MagicMock,
    tmp_path: Path,
    rate_after_boot: float,
    expected_baud_writes: list[float],
) -> None:
    """
    A port whose baud rate the firmware sets at boot does not make the upload fail.

    GIVEN: A step that changes a serial port's protocol and baud rate
    WHEN: The flight controller boots with its own baud rate for that protocol, as for ESC telemetry
    THEN: The baud rate is written again after the reset, only if it was replaced, and the upload is verified
    """
    mock_flight_controller = parameter_editor._flight_controller
    mock_local_filesystem.vehicle_dir = tmp_path
    mock_local_filesystem.doc_dict = {"SERIAL5_PROTOCOL": {"RebootRequired": True}}
    values = {"SERIAL5_PROTOCOL": -1.0, "SERIAL5_BAUD": 38.0}
    mock_flight_controller.fc_parameters = values
    mock_flight_controller.set_param.side_effect = lambda name, value: (values.update({name: value}), (True, ""))[1]
    mock_flight_controller.reset_and_reconnect.side_effect = lambda *_args: values.update({"SERIAL5_BAUD": rate_after_boot})
    mock_flight_controller.download_params.side_effect = lambda *_args, **_kwargs: (dict(values), ParDict())
    ask_retry_cancel = MagicMock(return_value=False)

    uploaded = parameter_editor.upload_external_params_workflow(
        {"SERIAL5_BAUD": Par(57.0), "SERIAL5_PROTOCOL": Par(16.0)}, MagicMock(), ask_retry_cancel, MagicMock()
    )

    assert uploaded is True
    ask_retry_cancel.assert_not_called()
    baud_writes = [c.args[1] for c in mock_flight_controller.set_param.call_args_list if c.args[0] == "SERIAL5_BAUD"]
    assert baud_writes == expected_baud_writes
    mock_flight_controller.reset_and_reconnect.assert_called_once()


@pytest.mark.parametrize("protocol", [2.0, 5.0], ids=["mavlink2", "gps"])
def test_baud_rate_lost_before_the_reset_is_reported_and_retried(
    parameter_editor: ParameterEditor,
    mock_local_filesystem: MagicMock,
    tmp_path: Path,
    protocol: float,
) -> None:
    """
    A baud rate that did not arrive before the reset is not hidden by writing it afterwards.

    GIVEN: A port that opens at its stored baud rate, and a link that loses the first baud rate write
    WHEN: The user uploads the step and accepts the retry
    THEN: The loss is reported, and the retry resets again so the port opens at the new baud rate
    """
    flight_controller = parameter_editor._flight_controller
    mock_local_filesystem.vehicle_dir = tmp_path
    mock_local_filesystem.doc_dict = {"SERIAL2_PROTOCOL": {"RebootRequired": True}}
    values = {"SERIAL2_PROTOCOL": 23.0, "SERIAL2_BAUD": 57.0}
    flight_controller.fc_parameters = values
    lost = ["SERIAL2_BAUD"]
    open_rates: list[float] = []

    def send(name: str, value: float) -> tuple[bool, str]:
        if name in lost:
            lost.remove(name)
        else:
            values[name] = value
        return True, ""

    flight_controller.set_param.side_effect = send
    flight_controller.reset_and_reconnect.side_effect = lambda *_args: open_rates.append(values["SERIAL2_BAUD"])
    flight_controller.download_params.side_effect = lambda *_args, **_kwargs: (dict(values), ParDict())
    ask_retry_cancel = MagicMock(return_value=True)

    uploaded = parameter_editor.upload_external_params_workflow(
        {"SERIAL2_BAUD": Par(460.0), "SERIAL2_PROTOCOL": Par(protocol)}, MagicMock(), ask_retry_cancel, MagicMock()
    )

    assert uploaded is True
    ask_retry_cancel.assert_called_once()
    assert "SERIAL2_BAUD" in ask_retry_cancel.call_args.args[1]
    assert open_rates == [57.0, 460.0]


@pytest.mark.parametrize(
    ("other_parameters", "expected_live_ids"),
    [({"SERIAL2_PROTOCOL": Par(2.0)}, [1.0, 42.0]), ({}, [42.0])],
    ids=["another-parameter-resets", "only-the-system-id"],
)
def test_system_id_not_stored_before_the_reset_is_reported_and_retried(
    parameter_editor: ParameterEditor,
    mock_local_filesystem: MagicMock,
    tmp_path: Path,
    other_parameters: dict[str, Par],
    expected_live_ids: list[float],
) -> None:
    """
    A system ID that was not stored before the reset is not hidden by writing it afterwards.

    GIVEN: Firmware that reads SYSID_THISMAV only at boot, and a first write that could not be verified
    WHEN: The user uploads the step and accepts the retry
    THEN: The failure is reported, and the retry resets again so the vehicle boots with the new ID
    """
    flight_controller = parameter_editor._flight_controller
    mock_local_filesystem.vehicle_dir = tmp_path
    mock_local_filesystem.doc_dict = {"SERIAL2_PROTOCOL": {"RebootRequired": True}}
    values = {"SERIAL2_PROTOCOL": 23.0, "SYSID_THISMAV": 1.0}
    flight_controller.fc_parameters = values
    lost = ["SYSID_THISMAV"]
    live_ids: list[float] = []

    def send(name: str, value: float) -> tuple[bool, str]:
        if name in lost:
            lost.remove(name)
            return False, "Could not verify the stored MAVLink system ID."
        values[name] = value
        return True, ""

    flight_controller.set_param.side_effect = send
    flight_controller.reset_and_reconnect.side_effect = lambda *_args: live_ids.append(values["SYSID_THISMAV"])
    flight_controller.download_params.side_effect = lambda *_args, **_kwargs: (dict(values), ParDict())
    ask_retry_cancel = MagicMock(return_value=True)
    show_error = MagicMock()

    uploaded = parameter_editor.upload_external_params_workflow(
        {"SYSID_THISMAV": Par(42.0)} | other_parameters, MagicMock(), ask_retry_cancel, show_error
    )

    assert uploaded is True
    ask_retry_cancel.assert_called_once()
    assert "SYSID_THISMAV" in ask_retry_cancel.call_args.args[1]
    show_error.assert_called_once()
    assert "Could not verify the stored MAVLink system ID." in show_error.call_args.args[1]
    assert live_ids == expected_live_ids


def test_absent_parameters_stay_removed_across_later_rebuilds(step_with_absent_candidate: ParameterEditor) -> None:
    """GIVEN a parameter reported absent, WHEN later probes rebuild the step, THEN it is not brought back from the file."""
    editor = step_with_absent_candidate
    editor.rebuild_current_step_parameters({"ABSENT"})

    editor.rebuild_current_step_parameters()

    assert "ABSENT" not in editor.current_step_parameters


def test_a_parameter_the_firmware_supplies_is_never_removed(step_with_absent_candidate: ParameterEditor) -> None:
    """GIVEN a stale absence report, WHEN the FC holds a value for that parameter, THEN the row is kept."""
    editor = step_with_absent_candidate
    editor.fc_parameters["ABSENT"] = 4.0

    editor.rebuild_current_step_parameters({"ABSENT"})

    assert editor.current_step_parameters["ABSENT"].fc_value_as_string == "4"
    assert not editor.has_absent_parameters_with_fc_value()


def test_recovery_keeps_unsaved_additions_and_deletions_when_an_absent_parameter_returns(
    step_with_absent_candidate: ParameterEditor, mock_local_filesystem: MagicMock
) -> None:
    """
    Preserve the user's pending changes when recovery restores a parameter.

    GIVEN: The user adds and edits one parameter and removes another after a presence check.
    WHEN: Recovery finds the previously absent parameter and the user saves the rebuilt step.
    THEN: The saved file contains the restored parameter and both user changes.
    """
    editor = step_with_absent_candidate
    editor.rebuild_current_step_parameters({"ABSENT"})
    editor.fc_parameters["NEW_GAIN"] = 3.0
    assert editor.add_parameter_to_current_file("NEW_GAIN")
    editor.current_step_parameters["NEW_GAIN"].set_new_value("4.5")
    editor.current_step_parameters["NEW_GAIN"].set_change_reason("User tuning")
    editor.delete_parameter_from_current_file("PARAM1")

    editor.fc_parameters.update({"ABSENT": 6.0, "NEW_GAIN": 5.0})
    editor.rebuild_current_step_parameters()

    assert editor.current_step_parameters["NEW_GAIN"].fc_value_as_string == "5"
    assert editor.handle_write_changes_workflow(
        annotate_params_into_files=False, ask_user_confirmation=MagicMock(return_value=True)
    )
    saved = mock_local_filesystem.export_to_param.call_args.args[0]
    assert set(saved) == {"ABSENT", "NEW_GAIN"}
    assert saved["ABSENT"].value == 2.0
    assert saved["NEW_GAIN"] == Par(4.5, "User tuning")


def test_a_later_download_restores_a_parameter_that_exists_after_a_reset(
    step_with_absent_candidate: ParameterEditor, mock_flight_controller: MagicMock
) -> None:
    """
    Absences are not permanent.

    GIVEN: ABSENT was removed from the step.
    WHEN: A download shows the firmware now provides it.
    THEN: The row returns with its file value so a later save cannot lose it.
    """
    editor = step_with_absent_candidate
    editor.rebuild_current_step_parameters({"ABSENT"})
    assert not editor.has_absent_parameters_with_fc_value()
    downloaded = {"PARAM1": 1.0, "ABSENT": 6.0}

    def download(*_args: object, **_kwargs: object) -> tuple[dict[str, float], dict]:
        mock_flight_controller.fc_parameters = downloaded  # the real FC updates its cache while downloading
        return downloaded, {}

    mock_flight_controller.download_params.side_effect = download

    with (
        patch.object(editor, "new_final_row_infos", return_value=[("Title", "Message")]),
        patch("ardupilot_methodic_configurator.data_model_parameter_editor.logging_info") as log_info,
    ):
        editor.download_flight_controller_parameters()

    log_info.assert_any_call("%s: %s", "Title", "Message")
    restored = editor.current_step_parameters["ABSENT"]
    assert restored.get_new_value() == 2.0
    assert restored.fc_value_as_string == "6"
    assert not editor.has_absent_parameters_with_fc_value()


def test_absences_do_not_carry_over_to_another_step(
    step_with_absent_candidate: ParameterEditor, mock_local_filesystem: MagicMock
) -> None:
    """GIVEN an absence in one step, WHEN another step declares the same name, THEN it is shown there."""
    editor = step_with_absent_candidate
    editor.rebuild_current_step_parameters({"ABSENT"})
    mock_local_filesystem.file_parameters["other.param"] = ParDict({"ABSENT": Par(2.0)})
    with (
        patch.object(editor, "_handle_file_jump_workflow", return_value="other.param"),
        patch.object(editor, "_download_files_for_step"),
    ):
        editor.handle_param_file_change_workflow(
            "other.param",
            forced=True,
            gui_complexity="normal",
            auto_open_documentation=False,
            handle_imu_temp_cal=MagicMock(),
            handle_copy_fc_values=MagicMock(return_value=False),
            handle_upload_file=MagicMock(return_value=True),
            ask_confirmation=MagicMock(),
            show_error=MagicMock(),
            show_info=MagicMock(),
        )
    editor.rebuild_current_step_parameters()

    assert "ABSENT" in editor.current_step_parameters


def test_presence_candidates_include_file_and_rendered_parameters_without_fc_values(
    parameter_editor: ParameterEditor, mock_local_filesystem: MagicMock, mock_flight_controller: MagicMock
) -> None:
    """GIVEN rendered and file-only names, WHEN choosing probes, THEN both are candidates unless the FC has them."""
    mock_local_filesystem.configuration_steps = {}
    mock_local_filesystem.file_parameters["test_file.param"] = ParDict({"FILE_ONLY": Par(1.0), "PARAM1": Par(1.0)})
    mock_flight_controller.fc_parameters = {"PARAM1": 1.0}
    parameter_editor.current_file = "test_file.param"
    parameter_editor.current_step_parameters = {"RENDERED_ONLY": ArduPilotParameter("RENDERED_ONLY", Par(1.0))}

    assert parameter_editor.get_fc_parameter_presence_candidates() == {"FILE_ONLY", "RENDERED_ONLY"}


def test_presence_rebuild_reports_each_message_only_once(parameter_editor: ParameterEditor) -> None:
    """GIVEN messages already shown, WHEN later rebuilds produce them again, THEN they are not shown twice."""
    shown, fresh = ("Title", "shown"), ("Title", "fresh")
    with patch.object(parameter_editor, "_repopulate_configuration_step_parameters") as repopulate:
        repopulate.side_effect = [([shown], [shown]), ([fresh], [fresh]), ([shown, fresh], [shown, fresh])]
        parameter_editor.rebuild_current_step_parameters()

        assert parameter_editor.rebuild_current_step_parameters() == ([fresh], [fresh])
        assert parameter_editor.rebuild_current_step_parameters() == ([], [])


@pytest.mark.parametrize(
    ("previous_editable", "new_editable", "restored"),
    [(True, True, True), (False, True, False), (True, False, False)],
)
def test_unsaved_edits_are_restored_only_between_editable_parameters(
    parameter_editor: ParameterEditor, previous_editable: bool, new_editable: bool, restored: bool
) -> None:
    """GIVEN an unsaved edit, WHEN the rebuilt parameter is not editable (or was not), THEN the edit is not forced onto it."""
    previous = ArduPilotParameter("PARAM", Par(1.0), metadata={"ReadOnly": not previous_editable})
    previous.set_new_value("5")
    rebuilt = ArduPilotParameter("PARAM", Par(1.0), metadata={"ReadOnly": not new_editable})
    parameter_editor.current_step_parameters = {"PARAM": rebuilt}

    parameter_editor._restore_unsaved_parameter_edits({"PARAM": previous})  # pylint: disable=protected-access

    assert rebuilt.get_new_value() == (5.0 if restored else 1.0)


class TestExternalParameterFiles:
    """Validate loading external files without adding them to the AMC project."""

    def test_loads_external_parameter_file_with_fc_context(self, parameter_editor, mock_local_filesystem, tmp_path) -> None:
        parameter_file = tmp_path / "external.parm"
        parameter_file.write_text("PARAM1,2.5\nPARAM3,4\n", encoding="utf-8")

        parameters = parameter_editor.load_external_parameter_file(str(parameter_file))

        assert list(parameters) == ["PARAM1", "PARAM3"]
        assert parameters["PARAM1"].get_new_value() == 2.5
        assert parameters["PARAM1"].fc_value_as_string == "1"
        assert not parameters["PARAM3"].has_fc_value
        assert "external.parm" not in mock_local_filesystem.file_parameters

    def test_converts_edited_external_parameters_for_upload(self, parameter_editor) -> None:
        parameter = ArduPilotParameter("PARAM1", Par(2.5), fc_value=1.0)
        update_result = parameter_editor.update_parameter_object(parameter, "3.5")

        selected_params = parameter_editor.parameters_as_par_dict({"PARAM1": parameter})

        assert update_result.status is ParameterValueUpdateStatus.UPDATED
        assert selected_params == {"PARAM1": Par(3.5, "")}


class TestExternalParameterUploadWorkflow:
    """Protect the boundary between one-off FC uploads and AMC project progress."""

    def test_external_editor_keeps_followup_downloads_in_private_directory(self, parameter_editor, tmp_path) -> None:
        """Upload verification downloads must not overwrite the compared file."""
        private_dir = tmp_path / "private-downloads"
        parameter_editor._flight_controller.download_params.return_value = ({"P1": 2.0}, ParDict())
        external_editor = ParameterEditor(
            "",
            parameter_editor._flight_controller,
            parameter_editor._local_filesystem,
            parameter_download_dir=private_dir,
        )

        external_editor.download_flight_controller_parameters(persist_project_state=False)

        parameter_editor._flight_controller.download_params.assert_called_once_with(
            None, private_dir / "complete.param", private_dir / "00_default.param", response_timeout=None
        )

    def test_successful_external_upload_does_not_persist_project_state(self, parameter_editor, tmp_path) -> None:
        """
        Upload external values without persisting AMC project state.

        GIVEN a changed parameter loaded outside the AMC project
        WHEN the external upload succeeds and validates against the FC
        THEN no step marker, tuning report, or FC-difference export is written.
        """
        parameter_editor._local_filesystem.vehicle_dir = tmp_path
        parameter_editor._flight_controller.fc_parameters = {"P1": 1.0}
        parameter_editor._local_filesystem.doc_dict = {"P1": {"RebootRequired": False}}
        parameter_editor._should_export_fc_params_diff = True

        def accept_parameter(name: str, value: float) -> tuple[bool, str]:
            parameter_editor._flight_controller.fc_parameters[name] = value
            return True, ""

        parameter_editor._flight_controller.set_param.side_effect = accept_parameter
        parameter_editor._flight_controller.download_params.side_effect = lambda *_args, **_kwargs: (
            dict(parameter_editor._flight_controller.fc_parameters),
            ParDict({"P1": Par(0.0)}),
        )

        with (
            patch.object(parameter_editor, "_update_tuning_report") as update_report,
            patch.object(parameter_editor, "_export_fc_params_missing_or_different") as export_difference,
        ):
            result = parameter_editor.upload_external_params_workflow(
                {"P1": Par(2.0)},
                ask_confirmation=MagicMock(return_value=True),
                ask_retry_cancel=MagicMock(return_value=False),
                show_error=MagicMock(),
            )

        assert result is True
        assert parameter_editor._flight_controller.fc_parameters["P1"] == 2.0
        parameter_editor._flight_controller.download_params.assert_called_once_with(
            None,
            tmp_path / "complete.param",
            tmp_path / "00_default.param",
            response_timeout=None,
        )
        parameter_editor._local_filesystem.write_last_uploaded_filename.assert_not_called()
        parameter_editor._local_filesystem.write_param_default_values_to_file.assert_not_called()
        update_report.assert_not_called()
        export_difference.assert_not_called()

    def test_external_upload_requiring_reset_does_not_persist_redownloads(self, parameter_editor, tmp_path) -> None:
        """
        Refresh AMC parameter snapshots when an external parameter upload requires a reboot.

        GIVEN: An external parameter whose upload requires a flight-controller reset
        WHEN: The upload re-downloads parameters after reconnecting and for validation
        THEN: Both downloads refresh the AMC parameter snapshot files
        AND: Returned defaults do not update AMC-managed default-value data.
        """
        # Arrange: The reboot-required parameter changes the simulated FC state.
        parameter_editor._local_filesystem.vehicle_dir = tmp_path
        parameter_editor._flight_controller.fc_parameters = {"P1": 1.0}
        parameter_editor._local_filesystem.doc_dict = {"P1": {"RebootRequired": True}}
        parameter_editor._flight_controller.reset_and_reconnect.return_value = None

        def accept_parameter(name: str, value: float) -> tuple[bool, str]:
            parameter_editor._flight_controller.fc_parameters[name] = value
            return True, ""

        parameter_editor._flight_controller.set_param.side_effect = accept_parameter
        parameter_editor._flight_controller.download_params.side_effect = lambda *_args, **_kwargs: (
            dict(parameter_editor._flight_controller.fc_parameters),
            ParDict({"P1": Par(0.0)}),
        )

        # Act: Upload an external parameter that triggers reset and validation downloads.
        result = parameter_editor.upload_external_params_workflow(
            {"P1": Par(2.0)},
            ask_confirmation=MagicMock(return_value=True),
            ask_retry_cancel=MagicMock(return_value=False),
            show_error=MagicMock(),
        )

        # Assert: Both downloads update the intended AMC snapshot files, rather
        # than falling back to the process working directory on MAVFTP.
        assert result is True
        assert parameter_editor._flight_controller.download_params.call_args_list == [
            call(None, tmp_path / "complete.param", tmp_path / "00_default.param", response_timeout=None),
            call(None, tmp_path / "complete.param", tmp_path / "00_default.param", response_timeout=None),
        ]
        parameter_editor._local_filesystem.write_param_default_values_to_file.assert_not_called()
        parameter_editor._local_filesystem.write_last_uploaded_filename.assert_not_called()

    def test_quadplane_frame_class_upload_resets_without_reboot_metadata(self, parameter_editor, tmp_path) -> None:
        """
        Reboot the FC after uploading a new QuadPlane frame class.

        GIVEN: A Q_FRAME_CLASS change whose metadata has no RebootRequired flag
        WHEN: The parameter is uploaded
        THEN: It is written before the reset
        AND: The flight controller is reset, because ArduPlane builds the motor mixer only at boot.
        """
        # Arrange: The FC still uses the Quad frame class.
        parameter_editor._local_filesystem.vehicle_dir = tmp_path
        parameter_editor._flight_controller.fc_parameters = {"Q_FRAME_CLASS": 1.0}
        parameter_editor._local_filesystem.doc_dict = {"Q_FRAME_CLASS": {"RebootRequired": False}}
        parameter_editor._flight_controller.reset_and_reconnect.return_value = None

        def accept_parameter(name: str, value: float) -> tuple[bool, str]:
            parameter_editor._flight_controller.fc_parameters[name] = value
            return True, ""

        parameter_editor._flight_controller.set_param.side_effect = accept_parameter
        parameter_editor._flight_controller.download_params.side_effect = lambda *_args, **_kwargs: (
            dict(parameter_editor._flight_controller.fc_parameters),
            ParDict({"Q_FRAME_CLASS": Par(1.0)}),
        )

        # Act: Upload the Hexa frame class.
        result = parameter_editor.upload_external_params_workflow(
            {"Q_FRAME_CLASS": Par(2.0)},
            ask_confirmation=MagicMock(return_value=True),
            ask_retry_cancel=MagicMock(return_value=False),
            show_error=MagicMock(),
        )

        # Assert: The frame class was written and the FC was reset so it takes effect.
        assert result is True
        parameter_editor._flight_controller.set_param.assert_any_call("Q_FRAME_CLASS", 2.0)
        parameter_editor._flight_controller.reset_and_reconnect.assert_called_once()

    def test_upload_stops_when_post_reset_parameter_download_fails(self, parameter_editor, tmp_path) -> None:
        """
        Do not send remaining parameters after a reset without a valid FC snapshot.

        GIVEN: A reboot-required parameter followed by a normal parameter
        WHEN: Re-downloading parameters after reconnecting fails
        THEN: The normal parameter is not uploaded and the user is informed
        """
        parameter_editor._local_filesystem.vehicle_dir = tmp_path
        parameter_editor._flight_controller.fc_parameters = {"RESET_PARAM": 1.0, "REMAINING_PARAM": 1.0}
        parameter_editor._local_filesystem.doc_dict = {
            "RESET_PARAM": {"RebootRequired": True},
            "REMAINING_PARAM": {"RebootRequired": False},
        }
        parameter_editor._flight_controller.reset_and_reconnect.return_value = None
        parameter_editor._flight_controller.set_param.return_value = (True, "")
        parameter_editor._flight_controller.download_params.return_value = ({}, ParDict())
        show_error = MagicMock()

        result = parameter_editor.upload_external_params_workflow(
            {"RESET_PARAM": Par(2.0), "REMAINING_PARAM": Par(2.0)},
            ask_confirmation=MagicMock(return_value=True),
            ask_retry_cancel=MagicMock(return_value=False),
            show_error=show_error,
        )

        assert result is False
        parameter_editor._flight_controller.set_param.assert_called_once_with("RESET_PARAM", 2.0)
        show_error.assert_called_once_with(
            "ArduPilot methodic configurator",
            "Could not download parameters after resetting the flight controller. Upload was stopped.",
        )

    def test_failed_external_upload_returns_failure_after_validation(self, parameter_editor, tmp_path) -> None:
        """
        Propagate external upload validation failures.

        GIVEN an FC that rejects an external parameter write
        WHEN re-download confirms that the requested value was not applied
        THEN the workflow reports failure so the modal can remain open.
        """
        parameter_editor._local_filesystem.vehicle_dir = tmp_path
        parameter_editor._flight_controller.fc_parameters = {"P1": 1.0}
        parameter_editor._local_filesystem.doc_dict = {"P1": {"RebootRequired": False}}
        parameter_editor._flight_controller.set_param.return_value = (False, "rejected")
        parameter_editor._flight_controller.download_params.return_value = ({"P1": 1.0}, {})
        ask_retry_cancel = MagicMock(return_value=False)

        result = parameter_editor.upload_external_params_workflow(
            {"P1": Par(2.0)},
            ask_confirmation=MagicMock(return_value=True),
            ask_retry_cancel=ask_retry_cancel,
            show_error=MagicMock(),
        )

        assert result is False
        ask_retry_cancel.assert_called_once()
        parameter_editor._local_filesystem.write_last_uploaded_filename.assert_not_called()

    def test_external_boot_delay_controls_reset_wait(self, parameter_editor) -> None:
        """
        Calculate reset timing from the external upload payload.

        GIVEN an external payload with a longer BRD_BOOT_DELAY than the current AMC step and FC
        WHEN a reset-required parameter is uploaded
        THEN reconnect waits for the external boot delay plus its safety second.
        """
        parameter_editor.current_step_parameters = {
            "BRD_BOOT_DELAY": ArduPilotParameter("BRD_BOOT_DELAY", Par(1000), fc_value=2000),
        }
        parameter_editor._flight_controller.fc_parameters = {"BRD_BOOT_DELAY": 2000}
        parameter_editor._local_filesystem.doc_dict = {"BRD_BOOT_DELAY": {"RebootRequired": True}}
        parameter_editor._flight_controller.reset_and_reconnect.return_value = None

        reset_happened, uploaded, reset_succeeded = parameter_editor.upload_parameters_that_require_reset_workflow(
            {"BRD_BOOT_DELAY": Par(7000)}, MagicMock(return_value=True), MagicMock()
        )

        assert reset_happened is True
        assert reset_succeeded is True
        assert uploaded == {"BRD_BOOT_DELAY"}
        parameter_editor._flight_controller.reset_and_reconnect.assert_called_once_with(None, 8)


class TestParameterFilteringWorkflows:
    """Test parameter filtering business logic workflows."""

    def test_user_can_filter_fc_parameters_excluding_defaults_and_readonly(self, parameter_editor) -> None:
        """
        User can filter FC parameters to exclude default values and read-only parameters.

        GIVEN: A user has FC parameters with defaults and read-only parameters
        WHEN: They filter using _get_non_default_non_read_only_fc_params
        THEN: Only non-default, writable parameters should remain
        """
        # Arrange: Set up FC parameters with mixed types
        fc_params = {
            "PARAM_NORMAL": 5.0,  # Normal parameter, non-default
            "PARAM_DEFAULT": 1.0,  # Default parameter, should be filtered
            "PARAM_READONLY": 10.0,  # Read-only parameter, should be filtered
            "PARAM_WRITABLE": 15.0,  # Normal writable parameter
        }

        default_params = ParDict(
            {
                "PARAM_DEFAULT": Par(1.0, "Default value"),
            }
        )

        doc_dict = {
            "PARAM_READONLY": {"ReadOnly": True},
            "PARAM_NORMAL": {"ReadOnly": False},
            "PARAM_WRITABLE": {"ReadOnly": False},
        }

        parameter_editor._flight_controller.fc_parameters = fc_params
        parameter_editor._local_filesystem.param_default_dict = default_params
        parameter_editor._local_filesystem.doc_dict = doc_dict

        # Act: Filter the parameters
        result = parameter_editor._get_non_default_non_read_only_fc_params()

        # Assert: Only non-default, writable parameters remain
        assert len(result) == 2
        assert "PARAM_NORMAL" in result
        assert "PARAM_WRITABLE" in result
        assert "PARAM_DEFAULT" not in result  # Filtered as default
        assert "PARAM_READONLY" not in result  # Filtered as read-only

    def test_user_receives_empty_result_when_no_fc_parameters_available(self, parameter_editor) -> None:
        """
        User receives empty result when no FC parameters are available for filtering.

        GIVEN: A user has no FC parameters available
        WHEN: They attempt to filter parameters
        THEN: An empty ParDict should be returned
        """
        # Arrange: No FC parameters available
        parameter_editor._flight_controller.fc_parameters = {}

        # Act: Attempt to filter empty parameters
        result = parameter_editor._get_non_default_non_read_only_fc_params()

        # Assert: Empty result returned
        assert len(result) == 0
        assert isinstance(result, ParDict)

    def test_user_can_filter_parameters_with_missing_documentation(self, parameter_editor) -> None:
        """
        User can filter parameters even when documentation is incomplete.

        GIVEN: A user has FC parameters with incomplete documentation
        WHEN: They filter parameters
        THEN: Parameters without documentation should be treated as writable
        """
        # Arrange: FC parameters with incomplete documentation
        fc_params = {
            "PARAM_WITH_DOCS": 5.0,  # Has documentation
            "PARAM_NO_DOCS": 10.0,  # Missing from doc_dict
        }

        doc_dict = {
            "PARAM_WITH_DOCS": {"ReadOnly": False},
            # PARAM_NO_DOCS intentionally missing
        }

        parameter_editor._flight_controller.fc_parameters = fc_params
        parameter_editor._local_filesystem.param_default_dict = ParDict()
        parameter_editor._local_filesystem.doc_dict = doc_dict

        # Act: Filter parameters with incomplete documentation
        result = parameter_editor._get_non_default_non_read_only_fc_params()

        # Assert: Both parameters included (missing docs treated as writable)
        assert len(result) == 2
        assert "PARAM_WITH_DOCS" in result
        assert "PARAM_NO_DOCS" in result


class TestUploadPreconditions:
    """Test validation logic before uploading parameters."""

    def test_user_is_warned_when_no_parameters_selected(self, parameter_editor: ParameterEditor) -> None:
        """User receives warning if attempting to upload without selecting parameters."""
        show_warning = MagicMock()

        result = parameter_editor.ensure_upload_preconditions({}, show_warning)

        assert result is False
        show_warning.assert_called_once()

    def test_user_is_warned_when_no_fc_parameters_available(self, parameter_editor: ParameterEditor) -> None:
        """User receives warning when FC parameters were never downloaded."""
        parameter_editor._flight_controller.fc_parameters = {}  # pylint: disable=protected-access
        show_warning = MagicMock()
        selected_params = {"ROLL_P": 0.2}

        result = parameter_editor.ensure_upload_preconditions(selected_params, show_warning)

        assert result is False
        show_warning.assert_called_once()

    def test_user_can_continue_when_preconditions_are_met(self, parameter_editor: ParameterEditor) -> None:
        """Workflow proceeds when parameters are selected and FC data is available."""
        parameter_editor._flight_controller.fc_parameters = {"ROLL_P": 0.1}  # pylint: disable=protected-access
        show_warning = MagicMock()
        selected_params = {"ROLL_P": 0.2}

        result = parameter_editor.ensure_upload_preconditions(selected_params, show_warning)

        assert result is True
        show_warning.assert_not_called()


class TestParameterExportWorkflows:
    """Test parameter export business logic workflows."""

    def test_user_can_export_missing_parameters_with_range_filename(self, parameter_editor) -> None:
        """
        User can export FC parameters missing from AMC files with descriptive filename.

        GIVEN: A user has FC parameters that differ from AMC parameter files
        WHEN: They export missing/different parameters
        THEN: Parameters should be exported with a range-based filename
        """
        # Arrange: Set up FC parameters and AMC files
        fc_params = ParDict(
            {
                "FC_ONLY_PARAM": Par(5.0, "FC only"),
                "DIFFERENT_PARAM": Par(10.0, "Different value"),
                "SAME_PARAM": Par(1.0, "Same value"),
            }
        )

        amc_file_params = {
            "01_setup.param": ParDict(
                {
                    "DIFFERENT_PARAM": Par(15.0, "Original value"),
                    "SAME_PARAM": Par(1.0, "Same value"),
                }
            ),
            "00_default.param": ParDict(
                {
                    "DEFAULT_PARAM": Par(0.0, "Default"),
                }
            ),
        }

        parameter_editor._flight_controller.fc_parameters = {"test": "data"}
        parameter_editor._local_filesystem.file_parameters = amc_file_params

        # Act: Export missing/different parameters
        parameter_editor._export_fc_params_missing_or_different_in_amc_files(fc_params, "01_setup.param")

        # Assert: Export called with correct filename and parameters
        expected_filename = "fc_params_missing_or_different_in_the_amc_param_files_01_setup_to_01_setup.param"
        parameter_editor._local_filesystem.export_to_param.assert_called_once()
        args, kwargs = parameter_editor._local_filesystem.export_to_param.call_args

        assert args[1] == expected_filename
        assert kwargs["annotate_doc"] is False
        # Verify exported parameters contain differences
        exported_params = args[0]
        assert "FC_ONLY_PARAM" in exported_params
        assert "DIFFERENT_PARAM" in exported_params

    def test_user_sees_no_export_when_parameters_match_amc_files(self, parameter_editor) -> None:
        """
        User sees no export when all FC parameters match AMC files.

        GIVEN: A user has FC parameters that perfectly match AMC parameter files
        WHEN: They attempt to export missing/different parameters
        THEN: No export should occur and appropriate log message should be shown
        """
        # Arrange: Matching FC and AMC parameters
        matching_params = ParDict(
            {
                "MATCHING_PARAM": Par(5.0, "Same value"),
            }
        )

        amc_file_params = {
            "01_setup.param": ParDict(
                {
                    "MATCHING_PARAM": Par(5.0, "AMC value"),
                }
            ),
        }

        parameter_editor._flight_controller.fc_parameters = {"test": "data"}
        parameter_editor._local_filesystem.file_parameters = amc_file_params

        with patch("ardupilot_methodic_configurator.data_model_parameter_editor.logging_info") as mock_log:
            # Act: Attempt to export when parameters match
            parameter_editor._export_fc_params_missing_or_different_in_amc_files(matching_params, "01_setup.param")

            # Assert: No export occurred and appropriate message logged
            parameter_editor._local_filesystem.export_to_param.assert_not_called()
            mock_log.assert_called_with("No FC parameters are missing or different from AMC parameter files")

    def test_user_handles_early_exit_when_no_fc_parameters(self, parameter_editor) -> None:
        """
        User handles graceful early exit when no FC parameters are available.

        GIVEN: A user has no FC parameters available
        WHEN: They attempt to export missing/different parameters
        THEN: The function should exit early without processing
        """
        # Arrange: No FC parameters available
        parameter_editor._flight_controller.fc_parameters = None

        # Act: Attempt export with no FC parameters
        parameter_editor._export_fc_params_missing_or_different_in_amc_files(ParDict(), "01_setup.param")

        # Assert: No processing occurred
        parameter_editor._local_filesystem.export_to_param.assert_not_called()

    def test_user_can_export_with_multi_file_range(self, parameter_editor) -> None:
        """
        User can export parameters with filenames reflecting multi-file ranges.

        GIVEN: A user processes multiple AMC parameter files
        WHEN: They export missing parameters after processing several files
        THEN: The filename should reflect the range from first to last processed file
        """
        # Arrange: Multiple AMC files with different content
        fc_params = ParDict(
            {
                "FC_PARAM": Par(10.0, "FC parameter"),
            }
        )

        amc_file_params = {
            "01_basic.param": ParDict({"BASIC_PARAM": Par(1.0, "Basic")}),
            "02_advanced.param": ParDict({"ADVANCED_PARAM": Par(2.0, "Advanced")}),
            "03_final.param": ParDict({"FINAL_PARAM": Par(3.0, "Final")}),
            "00_default.param": ParDict({"DEFAULT": Par(0.0, "Default")}),
        }

        parameter_editor._flight_controller.fc_parameters = {"test": "data"}
        parameter_editor._local_filesystem.file_parameters = amc_file_params

        # Act: Export parameters with multi-file range
        parameter_editor._export_fc_params_missing_or_different_in_amc_files(fc_params, "03_final.param")

        # Assert: Filename reflects correct range
        expected_filename = "fc_params_missing_or_different_in_the_amc_param_files_01_basic_to_03_final.param"
        parameter_editor._local_filesystem.export_to_param.assert_called_once()
        args, _ = parameter_editor._local_filesystem.export_to_param.call_args
        assert args[1] == expected_filename

    def test_user_handles_unknown_first_filename_gracefully(self, parameter_editor) -> None:
        """
        User handles case where no valid first configuration file is found.

        GIVEN: A user has only default parameter files
        WHEN: They attempt to export parameters
        THEN: The filename should use 'unknown' for missing first filename
        """
        # Arrange: Only default files available
        fc_params = ParDict(
            {
                "FC_PARAM": Par(5.0, "FC parameter"),
            }
        )

        amc_file_params = {
            "00_default.param": ParDict({"DEFAULT": Par(0.0, "Default")}),
        }

        parameter_editor._flight_controller.fc_parameters = {"test": "data"}
        parameter_editor._local_filesystem.file_parameters = amc_file_params

        # Act: Export with no valid first config file
        parameter_editor._export_fc_params_missing_or_different_in_amc_files(fc_params, "00_default.param")

        # Assert: Uses 'unknown' for missing first filename
        expected_filename = "fc_params_missing_or_different_in_the_amc_param_files_unknown_to_00_default.param"
        parameter_editor._local_filesystem.export_to_param.assert_called_once()
        args, _ = parameter_editor._local_filesystem.export_to_param.call_args
        assert args[1] == expected_filename


class TestConfigurationStepValidation:
    """Test configuration step validation business logic."""

    def test_user_can_validate_mandatory_configuration_steps(self, parameter_editor) -> None:
        """
        User can validate that certain configuration steps are mandatory and cannot be skipped.

        GIVEN: A user has configuration files with different naming patterns
        WHEN: They check if configuration steps are optional
        THEN: Files not starting with numbers should be considered mandatory
        """
        # Arrange: Configuration file names with different patterns
        test_cases = [
            ("01_mandatory_step.param", False),  # Numbered files are mandatory
            ("02_another_step.param", False),  # Numbered files are mandatory
            ("optional_step.param", True),  # Non-numbered files are optional
            ("advanced_config.param", True),  # Non-numbered files are optional
            ("complete.param", True),  # Special case: complete.param is optional
        ]

        for filename, expected_optional in test_cases:
            # Act: Check if configuration step is optional
            result = parameter_editor.is_configuration_step_optional(filename)

            # Assert: Expected optionality matches
            assert result == expected_optional, f"File {filename} should be {'optional' if expected_optional else 'mandatory'}"

    def test_user_handles_edge_cases_in_configuration_step_validation(self, parameter_editor) -> None:
        """
        User handles edge cases gracefully when validating configuration steps.

        GIVEN: A user has edge case configuration file names
        WHEN: They check if configuration steps are optional
        THEN: The validation should handle edge cases correctly
        """
        # Arrange: Edge case file names
        edge_cases = [
            ("", True),  # Empty filename should be considered optional
            ("0_invalid_number.param", True),  # Files starting with 0 are optional
            ("00_default.param", True),  # Files starting with 00 are optional (defaults)
            ("1.param", False),  # Single digit numbers should be mandatory
            ("10_config.param", False),  # Double digit numbers should be mandatory
            ("123_large_number.param", False),  # Large numbers should be mandatory
        ]

        for filename, expected_optional in edge_cases:
            # Act: Check edge case configuration step
            result = parameter_editor.is_configuration_step_optional(filename)

            # Assert: Edge cases handled correctly
            expected_msg = f"Edge case {filename} should be {'optional' if expected_optional else 'mandatory'}"
            assert result == expected_optional, expected_msg

    def test_user_validates_special_configuration_files(self, parameter_editor) -> None:
        """
        User validates special configuration files have correct optionality.

        GIVEN: A user has special configuration files like complete.param and defaults
        WHEN: They check if these configuration steps are optional
        THEN: Special files should follow expected optionality rules
        """
        # Arrange: Special configuration file names
        special_files = [
            ("complete.param", True),  # Complete files are always optional
            ("00_default.param", True),  # Default files are optional
            ("99_optional_final.param", False),  # Even high numbers are mandatory if numbered
        ]

        for filename, expected_optional in special_files:
            # Act: Check special configuration file
            result = parameter_editor.is_configuration_step_optional(filename)

            # Assert: Special files have correct optionality
            expected_msg = f"Special file {filename} should be {'optional' if expected_optional else 'mandatory'}"
            assert result == expected_optional, expected_msg


class TestParameterEditorIntegration:
    """Test ParameterEditor integration and core functionality."""

    def test_user_can_create_parameter_editor_dependencies(self, mock_flight_controller, mock_local_filesystem) -> None:
        """
        User can create a ParameterEditor with flight controller and filesystem dependencies.

        GIVEN: A user has flight controller and filesystem instances
        WHEN: They create a ParameterEditor
        THEN: The manager should properly store the dependencies
        """
        # Arrange: Dependencies are provided by fixtures

        # Act: Create ParameterEditor
        param_editor = ParameterEditor("00_default.param", mock_flight_controller, mock_local_filesystem)

        # Assert: Dependencies are properly stored
        assert param_editor._flight_controller is mock_flight_controller
        assert param_editor._local_filesystem is mock_local_filesystem

    def test_user_accesses_flight_controller_through_parameter_editor(self, parameter_editor) -> None:
        """
        User accesses flight controller functionality through the ParameterEditor.

        GIVEN: A user has a ParameterEditor instance
        WHEN: They access flight controller properties
        THEN: The flight controller should be accessible through the manager
        """
        # Arrange: ParameterEditor is provided by fixture

        # Act: Access flight controller through manager
        fc_params = parameter_editor._flight_controller.fc_parameters

        # Assert: Flight controller is accessible
        assert fc_params is not None
        assert isinstance(fc_params, dict)

    def test_user_can_read_the_flight_controller_banner(self, parameter_editor) -> None:
        """
        ParameterEditor exposes the banner captured by the flight controller.

        GIVEN: The flight controller has captured banner messages
        WHEN: The parameter editor requests the banner text
        THEN: The same messages are returned to the frontend
        """
        banner_text = ["ArduCopter V4.5.0", "ChibiOS: abc1234"]
        parameter_editor._flight_controller.banner_text_buffer = banner_text

        assert parameter_editor.get_fc_banner_text() == banner_text

    def test_user_accesses_filesystem_through_parameter_editor(self, parameter_editor) -> None:
        """
        User accesses filesystem functionality through the ParameterEditor.

        GIVEN: A user has a ParameterEditor instance
        WHEN: They access filesystem properties
        THEN: The filesystem should be accessible through the manager
        """
        # Arrange: ParameterEditor is provided by fixture

        # Act: Access filesystem through manager
        file_params = parameter_editor._local_filesystem.file_parameters

        # Assert: Filesystem is accessible
        assert file_params is not None
        assert isinstance(file_params, dict)


class TestParameterUploadWorkflows:
    """Test parameter upload business logic workflows."""

    def test_user_can_upload_parameters_requiring_reset_successfully(self, parameter_editor) -> None:
        """
        User can upload parameters that require reset to the flight controller.

        GIVEN: A user has parameters that require reset according to documentation
        WHEN: They upload parameters requiring reset
        THEN: Parameters should be uploaded and reset status should be reported correctly
        """
        # Arrange: Set up parameters requiring reset
        selected_params = {
            "PARAM_RESET_REQ": Par(1.0, "Requires reset"),
            "PARAM_TYPE": Par(2.0, "Type parameter"),
        }

        parameter_editor._flight_controller.fc_parameters = {}
        parameter_editor._local_filesystem.doc_dict = {
            "PARAM_RESET_REQ": {"RebootRequired": True},
            "PARAM_TYPE": {"RebootRequired": False},
        }

        # Mock the callbacks
        mock_ask_confirmation = MagicMock(return_value=True)
        mock_show_error = MagicMock()

        # Mock successful reset and reconnect (returns None for no error)
        parameter_editor._reset_and_reconnect_flight_controller = MagicMock(return_value=None)

        # Act: Upload parameters requiring reset
        reset_required, uploaded_params, reset_succeeded = parameter_editor.upload_parameters_that_require_reset_workflow(
            selected_params, mock_ask_confirmation, mock_show_error
        )

        # Assert: Reset required and both parameters were uploaded
        assert reset_required is True
        assert reset_succeeded is True
        assert "PARAM_RESET_REQ" in uploaded_params
        assert "PARAM_TYPE" in uploaded_params
        mock_show_error.assert_not_called()

    def test_user_handles_parameter_upload_errors_gracefully(self, parameter_editor) -> None:
        """
        User handles parameter upload errors gracefully with error messages.

        GIVEN: A user has parameters that will cause upload errors
        WHEN: They upload parameters with errors
        THEN: Error messages should be collected and returned
        """
        # Arrange: Mock set_param to raise ValueError and ensure parameter will be set
        selected_params = {"INVALID_PARAM": Par(1.0, "Invalid value")}
        parameter_editor._flight_controller.fc_parameters = {}  # Parameter not in FC, so it will try to set
        parameter_editor._local_filesystem.doc_dict = {"INVALID_PARAM": {"RebootRequired": True}}
        parameter_editor._flight_controller.set_param.side_effect = ValueError("Invalid parameter value")

        # Mock the callbacks
        mock_ask_confirmation = MagicMock(return_value=True)
        mock_show_error = MagicMock()

        # Act: Upload parameters with errors
        reset_required, uploaded_params, reset_succeeded = parameter_editor.upload_parameters_that_require_reset_workflow(
            selected_params, mock_ask_confirmation, mock_show_error
        )

        # Assert: Errors handled via callback
        assert reset_required is False  # No successful uploads
        assert reset_succeeded is True
        assert len(uploaded_params) == 0  # No parameters were uploaded
        mock_ask_confirmation.assert_not_called()
        mock_show_error.assert_called_once()
        error_call_args = mock_show_error.call_args[0]
        assert "Failed to set parameter" in error_call_args[1]  # Second argument is the error message

    def test_user_uploads_sid_axis_from_zero_to_nonzero_triggers_possible_reset(self, parameter_editor) -> None:
        """
        Uploading SID_AXIS from 0 to a non-zero value triggers a possible reset confirmation.

        GIVEN: SID_AXIS is currently 0 on the flight controller
        WHEN: The user uploads SID_AXIS with a new non-zero value
        THEN: A possible reset should be triggered (parameter added to reset_unsure_params)
        """
        # Arrange: SID_AXIS currently 0 on FC, new value is non-zero
        selected_params = {"SID_AXIS": Par(1.0, "Sys ID axis")}
        parameter_editor._flight_controller.fc_parameters = {"SID_AXIS": 0}
        parameter_editor._local_filesystem.doc_dict = {"SID_AXIS": {"RebootRequired": False}}
        parameter_editor._reset_and_reconnect_flight_controller = MagicMock(return_value=None)

        mock_ask_confirmation = MagicMock(return_value=True)
        mock_show_error = MagicMock()

        # Act
        reset_happened, uploaded_params, reset_succeeded = parameter_editor.upload_parameters_that_require_reset_workflow(
            selected_params, mock_ask_confirmation, mock_show_error
        )

        # Assert: Possible reset triggered and parameter uploaded
        assert reset_happened is True
        assert reset_succeeded is True
        assert "SID_AXIS" in uploaded_params
        mock_ask_confirmation.assert_called_once()
        mock_show_error.assert_not_called()

    def test_user_uploads_sid_axis_from_nonzero_to_different_nonzero_skips_reset(self, parameter_editor) -> None:
        """
        Uploading SID_AXIS from one non-zero value to another does not trigger a reset.

        GIVEN: SID_AXIS is currently non-zero on the flight controller
        WHEN: The user uploads SID_AXIS with a different non-zero value
        THEN: No possible reset should be triggered
        """
        # Arrange: SID_AXIS currently 1 on FC, new value is 2
        selected_params = {"SID_AXIS": Par(2.0, "Sys ID axis")}
        parameter_editor._flight_controller.fc_parameters = {"SID_AXIS": 1.0}
        parameter_editor._local_filesystem.doc_dict = {"SID_AXIS": {"RebootRequired": False}}
        parameter_editor._reset_and_reconnect_flight_controller = MagicMock(return_value=None)

        mock_ask_confirmation = MagicMock(return_value=False)
        mock_show_error = MagicMock()

        # Act
        reset_happened, uploaded_params, reset_succeeded = parameter_editor.upload_parameters_that_require_reset_workflow(
            selected_params, mock_ask_confirmation, mock_show_error
        )

        # Assert: No reset triggered; SID_AXIS is NOT in uploaded_params because it fell through
        # to the normal upload path (not handled by this workflow)
        assert reset_happened is False
        assert reset_succeeded is True
        assert "SID_AXIS" not in uploaded_params
        mock_ask_confirmation.assert_not_called()
        mock_show_error.assert_not_called()

    def test_user_uploads_sid_axis_from_nonzero_to_zero_skips_reset(self, parameter_editor) -> None:
        """
        Uploading SID_AXIS from a non-zero value to 0 does not trigger a reset.

        GIVEN: SID_AXIS is currently non-zero on the flight controller
        WHEN: The user uploads SID_AXIS with value 0
        THEN: No possible reset should be triggered
        """
        # Arrange: SID_AXIS currently 1 on FC, new value is 0
        selected_params = {"SID_AXIS": Par(0.0, "Sys ID axis")}
        parameter_editor._flight_controller.fc_parameters = {"SID_AXIS": 1.0}
        parameter_editor._local_filesystem.doc_dict = {"SID_AXIS": {"RebootRequired": False}}
        parameter_editor._reset_and_reconnect_flight_controller = MagicMock(return_value=None)

        mock_ask_confirmation = MagicMock(return_value=False)
        mock_show_error = MagicMock()

        # Act
        reset_happened, uploaded_params, reset_succeeded = parameter_editor.upload_parameters_that_require_reset_workflow(
            selected_params, mock_ask_confirmation, mock_show_error
        )

        # Assert: No reset triggered
        assert reset_happened is False
        assert reset_succeeded is True
        assert "SID_AXIS" not in uploaded_params
        mock_ask_confirmation.assert_not_called()
        mock_show_error.assert_not_called()

    def test_user_uploads_sid_axis_absent_from_fc_to_nonzero_triggers_possible_reset(self, parameter_editor) -> None:
        """
        Uploading SID_AXIS to a non-zero value when it is absent from FC (treated as 0) triggers a possible reset.

        GIVEN: SID_AXIS is not present in the flight controller parameter cache
        WHEN: The user uploads SID_AXIS with a non-zero value
        THEN: A possible reset should be triggered (absent value defaults to 0)
        """
        # Arrange: SID_AXIS not in FC params (defaults to 0), new value is non-zero
        selected_params = {"SID_AXIS": Par(3.0, "Sys ID axis")}
        parameter_editor._flight_controller.fc_parameters = {}
        parameter_editor._local_filesystem.doc_dict = {"SID_AXIS": {"RebootRequired": False}}
        parameter_editor._reset_and_reconnect_flight_controller = MagicMock(return_value=None)

        mock_ask_confirmation = MagicMock(return_value=True)
        mock_show_error = MagicMock()

        # Act
        reset_happened, uploaded_params, reset_succeeded = parameter_editor.upload_parameters_that_require_reset_workflow(
            selected_params, mock_ask_confirmation, mock_show_error
        )

        # Assert: Possible reset triggered and parameter uploaded
        assert reset_happened is True
        assert reset_succeeded is True
        assert "SID_AXIS" in uploaded_params
        mock_ask_confirmation.assert_called_once()
        mock_show_error.assert_not_called()


class TestFileDownloadUrlWorkflows:
    """Test file download URL workflow business logic methods with callback injection."""

    def test_user_can_complete_download_file_workflow_successfully(self, parameter_editor) -> None:
        """
        User can complete the download file workflow with callbacks.

        GIVEN: A user has a file that needs to be downloaded and valid workflow callbacks
        WHEN: They execute the download workflow with user confirmation
        THEN: The file should be downloaded successfully
        """
        # Arrange: Set up file info and callbacks
        selected_file = "test_file.param"
        url = "https://example.com/test.bin"
        local_filename = "test.bin"

        parameter_editor._local_filesystem.get_download_url_and_local_filename.return_value = (url, local_filename)
        parameter_editor._local_filesystem.vehicle_configuration_file_exists.return_value = False

        ask_confirmation_mock = MagicMock(return_value=True)
        show_error_mock = MagicMock()

        # Mock the download_file_from_url function to return success
        with patch("ardupilot_methodic_configurator.data_model_parameter_editor.download_file_from_url", return_value=True):
            # Act: Execute download workflow
            parameter_editor._download_files_for_step(
                selected_file,
                ask_confirmation=ask_confirmation_mock,
                show_error=show_error_mock,
            )

        # Assert: Workflow completed successfully
        ask_confirmation_mock.assert_called_once()
        show_error_mock.assert_not_called()

    def test_user_handles_download_failure_in_workflow(self, parameter_editor) -> None:
        """
        User handles download failure gracefully in the workflow.

        GIVEN: A user has a file that needs to be downloaded but download fails
        WHEN: They execute the download workflow
        THEN: Error should be shown for the failed download
        """
        # Arrange: Set up file info and failing download
        selected_file = "test_file.param"
        url = "https://example.com/test.bin"
        local_filename = "test.bin"

        parameter_editor._local_filesystem.get_download_url_and_local_filename.return_value = (url, local_filename)
        parameter_editor._local_filesystem.vehicle_configuration_file_exists.return_value = False

        ask_confirmation_mock = MagicMock(return_value=True)
        show_error_mock = MagicMock()

        # Mock the download_file_from_url function to return failure
        with patch("ardupilot_methodic_configurator.data_model_parameter_editor.download_file_from_url", return_value=False):
            # Act: Execute download workflow
            parameter_editor._download_files_for_step(
                selected_file,
                ask_confirmation=ask_confirmation_mock,
                show_error=show_error_mock,
            )

        # Assert: Workflow failed and error was shown
        ask_confirmation_mock.assert_called_once()
        show_error_mock.assert_called_once()

    def test_user_declines_download_in_workflow(self, parameter_editor) -> None:
        """
        User can decline download in the workflow.

        GIVEN: A user has a file that could be downloaded
        WHEN: They decline the download confirmation
        THEN: No download should occur
        """
        # Arrange: Set up file info and declining user
        selected_file = "test_file.param"
        url = "https://example.com/test.bin"
        local_filename = "test.bin"

        parameter_editor._local_filesystem.get_download_url_and_local_filename.return_value = (url, local_filename)
        parameter_editor._local_filesystem.vehicle_configuration_file_exists.return_value = False

        ask_confirmation_mock = MagicMock(return_value=False)
        show_error_mock = MagicMock()

        # Act: Execute download workflow
        parameter_editor._download_files_for_step(
            selected_file,
            ask_confirmation=ask_confirmation_mock,
            show_error=show_error_mock,
        )

        # Assert: Workflow succeeded without download
        ask_confirmation_mock.assert_called_once()
        show_error_mock.assert_not_called()


class TestSummaryFileWritingWorkflows:
    """Test summary file writing workflow business logic methods with callback injection."""

    def test_user_can_complete_summary_files_workflow_successfully(self, parameter_editor) -> None:
        """
        User can complete the entire summary files workflow with callbacks.

        GIVEN: A user has flight controller parameters and valid workflow callbacks
        WHEN: They execute the complete summary files workflow
        THEN: All summary files should be written and zip created with user interaction
        """
        # Arrange: Set up flight controller parameters
        parameter_editor._flight_controller.fc_parameters = {"PARAM1": 1.0, "PARAM2": 2.0}

        # Set up parameter summary generation
        parameter_summary = {
            "complete": ParDict({"PARAM1": Par(1.0), "PARAM2": Par(2.0)}),
            "read_only": ParDict({"PARAM1": Par(1.0)}),
            "calibrations": ParDict({"PARAM2": Par(2.0)}),
            "ids": ParDict(),
            "non_calibrations_non_ids": ParDict(),
        }

        # Set up filesystem mocks for file writing
        parameter_editor._local_filesystem.vehicle_configuration_file_exists.return_value = False
        parameter_editor._local_filesystem.zip_file_exists.return_value = False
        parameter_editor._local_filesystem.zip_file_path.return_value = "/path/to/vehicle.zip"

        # Set up mock callbacks
        show_info_mock = MagicMock()
        ask_confirmation_mock = MagicMock(return_value=True)

        with (
            patch.object(parameter_editor, "_generate_parameter_summary", return_value=parameter_summary),
            patch.object(parameter_editor, "_get_parameter_summary_msg", return_value="Summary message"),
        ):
            # Act: Execute workflow
            result = parameter_editor.write_summary_files_workflow(
                show_info=show_info_mock,
                ask_confirmation=ask_confirmation_mock,
            )

        # Assert: Workflow completed successfully
        assert result is True

        # Verify summary message was displayed
        show_info_mock.assert_any_call("Last parameter file processed", "Summary message")

        # Verify files were written
        parameter_editor._local_filesystem.export_to_param.assert_called()
        parameter_editor._local_filesystem.zip_files.assert_called_once()

    def test_user_handles_no_fc_parameters_in_workflow(self, parameter_editor) -> None:
        """
        User handles case where no flight controller parameters are available.

        GIVEN: A user has no flight controller parameters
        WHEN: They execute the summary files workflow
        THEN: Workflow should return False without any file operations
        """
        # Arrange: No flight controller parameters
        parameter_editor._flight_controller.fc_parameters = None

        # Set up mock callbacks
        show_info_mock = MagicMock()
        ask_confirmation_mock = MagicMock()

        # Act: Execute workflow
        result = parameter_editor.write_summary_files_workflow(
            show_info=show_info_mock,
            ask_confirmation=ask_confirmation_mock,
        )

        # Assert: Workflow returned False
        assert result is False

        # Verify no callbacks were called
        show_info_mock.assert_not_called()
        ask_confirmation_mock.assert_not_called()

    def test_user_can_decline_file_overwrite_in_workflow(self, parameter_editor) -> None:
        """
        User can decline to overwrite existing files in workflow.

        GIVEN: A user has parameters and existing files
        WHEN: They decline to overwrite files
        THEN: Files should not be written but zip creation should still be attempted
        """
        # Arrange: Set up flight controller parameters
        parameter_editor._flight_controller.fc_parameters = {"PARAM1": 1.0}

        # Set up parameter summary generation
        parameter_summary = {
            "complete": ParDict({"PARAM1": Par(1.0)}),
            "read_only": ParDict(),
            "calibrations": ParDict(),
            "ids": ParDict(),
            "non_calibrations_non_ids": ParDict(),
        }

        # Set up filesystem mocks - files exist
        parameter_editor._local_filesystem.vehicle_configuration_file_exists.return_value = True
        parameter_editor._local_filesystem.zip_file_exists.return_value = False

        # Set up mock callbacks - user declines overwrite
        show_info_mock = MagicMock()
        ask_confirmation_mock = MagicMock(return_value=False)

        with (
            patch.object(parameter_editor, "_generate_parameter_summary", return_value=parameter_summary),
            patch.object(parameter_editor, "_get_parameter_summary_msg", return_value="Summary message"),
        ):
            # Act: Execute workflow
            result = parameter_editor.write_summary_files_workflow(
                show_info=show_info_mock,
                ask_confirmation=ask_confirmation_mock,
            )

        # Assert: Workflow completed
        assert result is True

        # Verify summary message was displayed
        show_info_mock.assert_any_call("Last parameter file processed", "Summary message")

        # Verify confirmation was asked for file overwrite
        ask_confirmation_mock.assert_called()

        # Verify no files were exported (user declined)
        parameter_editor._local_filesystem.export_to_param.assert_not_called()

    def test_user_can_write_zip_file_with_confirmation_workflow(self, parameter_editor) -> None:
        """
        User can write zip file with confirmation workflow.

        GIVEN: A user has files to zip and provides confirmation
        WHEN: They execute zip file workflow
        THEN: Zip file should be created with user notification
        """
        # Arrange: Set up files to zip
        files_to_zip = [(True, "file1.param"), (False, "file2.param")]
        zip_file_path = "/path/to/vehicle.zip"

        # Set up filesystem mocks
        parameter_editor._local_filesystem.zip_file_exists.return_value = False
        parameter_editor._local_filesystem.zip_file_path.return_value = zip_file_path

        # Set up mock callbacks
        show_info_mock = MagicMock()
        ask_confirmation_mock = MagicMock(return_value=True)

        # Act: Execute zip workflow
        result = parameter_editor._write_zip_file_workflow(files_to_zip, show_info_mock, ask_confirmation_mock)

        # Assert: Zip file was written
        assert result is True

        # Verify zip files was called
        parameter_editor._local_filesystem.zip_files.assert_called_once_with(files_to_zip)

        # Verify user was notified about zip creation
        show_info_mock.assert_called_with(
            "Parameter files zipped",
            "All relevant files have been zipped into the \n"
            "/path/to/vehicle.zip file.\n\nYou can now upload this file to the ArduPilot Methodic\n"
            "Configuration Blog post on discuss.ardupilot.org.",
        )


class TestConnectedFlightControllerFactory:
    """Test creation of a standalone parameter model from a connected controller."""

    def test_uses_connected_firmware_metadata_and_downloaded_defaults(self) -> None:
        """The model factory creates an external filesystem for the connected FC firmware."""
        flight_controller = MagicMock()
        flight_controller.info = SimpleNamespace(vehicle_type="ArduPlane", flight_sw_version="4.6.3")
        downloaded_parameters = {"ROLL_P": 0.1}
        default_parameters = ParDict({"ROLL_P": Par(0.0)})
        flight_controller.download_params.return_value = (downloaded_parameters, default_parameters)
        filesystem = MagicMock()

        with patch(
            "ardupilot_methodic_configurator.data_model_parameter_editor.LocalFilesystem.for_external_parameter_file",
            return_value=filesystem,
        ) as create_filesystem:
            parameter_editor = ParameterEditor.for_connected_flight_controller(flight_controller, "vehicle")

        create_filesystem.assert_called_once_with("vehicle", "ArduPlane", "4.6.3", default_parameters)
        flight_controller.download_params.assert_called_once_with(
            parameter_values_filename=Path("vehicle") / "complete.param",
            parameter_defaults_filename=Path("vehicle") / "00_default.param",
        )
        assert parameter_editor._flight_controller is flight_controller
        assert parameter_editor._local_filesystem is filesystem

    def test_vehicle_type_override_is_passed_to_metadata_loader(self) -> None:
        """An explicit vehicle type takes precedence over the controller report."""
        flight_controller = MagicMock()
        flight_controller.info = SimpleNamespace(vehicle_type="ArduPlane", flight_sw_version="4.6.3")
        flight_controller.download_params.return_value = ({"ROLL_P": 0.1}, ParDict())

        with patch(
            "ardupilot_methodic_configurator.data_model_parameter_editor.LocalFilesystem.for_external_parameter_file",
            return_value=MagicMock(),
        ) as create_filesystem:
            ParameterEditor.for_connected_flight_controller(flight_controller, "vehicle", "Copter")

        create_filesystem.assert_called_once_with("vehicle", "Copter", "4.6.3", ParDict())

    def test_empty_parameter_download_fails_before_metadata_loading(self) -> None:
        """Metadata is not fetched when the FC did not provide parameters."""
        flight_controller = MagicMock()
        flight_controller.download_params.return_value = ({}, ParDict())

        with (
            patch(
                "ardupilot_methodic_configurator.data_model_parameter_editor.LocalFilesystem.for_external_parameter_file"
            ) as create_filesystem,
            pytest.raises(ValueError, match="Could not download parameters"),
        ):
            ParameterEditor.for_connected_flight_controller(flight_controller, "vehicle")

        create_filesystem.assert_not_called()


class TestFlightControllerDownloadWorkflows:
    """Test flight controller parameter download business logic workflows."""

    def test_user_can_download_flight_controller_parameters_successfully(self, parameter_editor) -> None:
        """
        User can download parameters from flight controller.

        GIVEN: A user has a connected flight controller
        WHEN: They download parameters
        THEN: Parameters should be downloaded and stored
        """
        # Arrange: Set up mock flight controller download
        expected_fc_params = {"PARAM1": 1.0, "PARAM2": 2.0}
        expected_defaults = {"PARAM1": 0.0, "PARAM2": 0.0}

        # Mock download_params to return the expected parameters AND update fc_parameters
        def mock_download_params_side_effect(
            _progress_callback,
            _complete_param_path,
            _default_param_path,
            *,
            response_timeout: float | None,
        ) -> tuple[dict, dict]:
            assert response_timeout is None
            parameter_editor._flight_controller.fc_parameters = expected_fc_params.copy()
            return (expected_fc_params, expected_defaults)

        parameter_editor._flight_controller.download_params.side_effect = mock_download_params_side_effect

        # Act: Download parameters
        fc_params, defaults = parameter_editor.download_flight_controller_parameters()

        # Assert: Parameters were downloaded and stored
        parameter_editor._flight_controller.download_params.assert_called_once()
        assert fc_params == expected_fc_params
        assert defaults == expected_defaults
        assert parameter_editor._flight_controller.fc_parameters == expected_fc_params
        parameter_editor._local_filesystem.write_param_default_values_to_file.assert_called_once_with(expected_defaults)

    def test_user_can_download_parameters_with_progress_callback(self, parameter_editor) -> None:
        """
        User can download parameters with progress callback.

        GIVEN: A user has a progress callback function
        WHEN: They download parameters with callback
        THEN: Progress callback should be used during download
        """
        # Arrange: Set up mock callback and download
        progress_callback = MagicMock()
        get_progress_callback = MagicMock(return_value=progress_callback)
        expected_fc_params = {"PARAM1": 1.0}
        expected_defaults = {"PARAM1": 0.0}
        parameter_editor._flight_controller.download_params.return_value = (expected_fc_params, expected_defaults)

        # Act: Download with progress callback
        parameter_editor.download_flight_controller_parameters(get_progress_callback)

        # Assert: Callback was passed to download
        args, _kwargs = parameter_editor._flight_controller.download_params.call_args
        assert args[0] == progress_callback

    def test_user_handles_download_without_default_values(self, parameter_editor) -> None:
        """
        User handles download when no default values are available.

        GIVEN: A download that returns no default values
        WHEN: User downloads parameters
        THEN: Download should complete without writing defaults
        """
        # Arrange: Set up download with no defaults
        expected_fc_params = {"PARAM1": 1.0}
        parameter_editor._flight_controller.download_params.return_value = (expected_fc_params, None)

        # Act: Download parameters
        fc_params, defaults = parameter_editor.download_flight_controller_parameters()

        # Assert: Parameters downloaded but no defaults written
        assert fc_params == expected_fc_params
        assert defaults is None
        parameter_editor._local_filesystem.write_param_default_values_to_file.assert_not_called()

    def test_download_updates_fc_values_in_current_step_parameters(self, parameter_editor) -> None:
        """
        Downloaded FC parameters update FC values in current step ArduPilotParameter objects.

        GIVEN: Current step has parameters with old FC values
        WHEN: Parameters are downloaded from FC
        THEN: ArduPilotParameter objects should have updated FC values
        """
        # Arrange: Set up current step parameters with old FC values
        param1 = ArduPilotParameter("ROLL_P", Par(0.1))
        param1._fc_value = 0.1  # Old value
        param2 = ArduPilotParameter("PITCH_P", Par(0.15))
        param2._fc_value = 0.15  # Old value

        parameter_editor.current_step_parameters = {
            "ROLL_P": param1,
            "PITCH_P": param2,
        }

        # Mock download to return new values
        new_fc_params = {"ROLL_P": 0.12, "PITCH_P": 0.18, "YAW_P": 0.25}
        parameter_editor._flight_controller.download_params.return_value = (new_fc_params, None)

        # Act: Download parameters
        parameter_editor.download_flight_controller_parameters()

        # Assert: FC values are updated in existing parameter objects
        assert param1._fc_value == 0.12
        assert param2._fc_value == 0.18
        # YAW_P not in current_step_parameters, so not updated anywhere

    def test_download_clears_fc_value_for_parameter_missing_from_successful_snapshot(
        self, parameter_editor: ParameterEditor, mock_flight_controller: MagicMock
    ) -> None:
        """
        A successful snapshot clears stale FC values for missing current-step parameters.

        GIVEN: Two current-step parameters have known FC values
        WHEN: A successful download contains only one of those parameters
        THEN: The included parameter is updated and the missing parameter's FC value becomes None
        """
        present_parameter = ArduPilotParameter("ROLL_P", Par(0.1), fc_value=0.1)
        missing_parameter = ArduPilotParameter("PITCH_P", Par(0.15), fc_value=0.15)
        parameter_editor.current_step_parameters = {
            "ROLL_P": present_parameter,
            "PITCH_P": missing_parameter,
        }
        mock_flight_controller.download_params.return_value = ({"ROLL_P": 0.12}, None)

        parameter_editor.download_flight_controller_parameters()

        assert present_parameter._fc_value == 0.12
        assert missing_parameter._fc_value is None

    def test_download_skips_updating_parameters_not_in_current_step(self, parameter_editor) -> None:
        """
        Downloaded parameters not in current step don't cause errors.

        GIVEN: Downloaded parameters include ones not in current step
        WHEN: Parameters are downloaded from FC
        THEN: Only current step parameters should be updated
        AND: No errors should occur for extra parameters
        """
        # Arrange: Current step has only one parameter
        param1 = ArduPilotParameter("ROLL_P", Par(0.1))
        parameter_editor.current_step_parameters = {"ROLL_P": param1}

        # Download includes parameters not in current step
        new_fc_params = {"ROLL_P": 0.12, "PITCH_P": 0.18, "YAW_P": 0.25}
        parameter_editor._flight_controller.download_params.return_value = (new_fc_params, None)

        # Act: Download parameters (should not raise)
        parameter_editor.download_flight_controller_parameters()

        # Assert: Only ROLL_P was updated
        assert param1._fc_value == 0.12


class TestFlightControllerResetWorkflows:
    """Test flight controller reset and reconnection business logic workflows."""

    def test_user_can_calculate_reset_time_from_boot_delay(self, parameter_editor) -> None:
        """
        User can calculate reset time based on boot delay parameters.

        GIVEN: A user has boot delay parameters configured
        WHEN: They calculate reset time
        THEN: Time should be calculated from max boot delay
        """
        # Arrange: Set up boot delay parameters in domain model
        brd_boot_delay_param = ArduPilotParameter(
            name="BRD_BOOT_DELAY",
            par_obj=Par(5000.0, ""),  # 5 seconds
            metadata={},
            default_par=Par(0.0, ""),
            fc_value=3000.0,  # 3 seconds
        )
        parameter_editor.current_step_parameters = {"BRD_BOOT_DELAY": brd_boot_delay_param}
        parameter_editor._flight_controller.fc_parameters = {"BRD_BOOT_DELAY": 3000}  # 3 seconds

        # Act: Calculate reset time
        reset_time = parameter_editor._calculate_reset_time()

        # Assert: Time calculated from max delay (5 seconds + 1)
        assert reset_time == 6

    def test_user_handles_missing_boot_delay_parameters(self, parameter_editor) -> None:
        """
        User handles missing boot delay parameters gracefully.

        GIVEN: No boot delay parameters are configured
        WHEN: User calculates reset time
        THEN: Default minimal time should be used
        """
        # Arrange: Set up empty parameters
        parameter_editor._local_filesystem.file_parameters = {"00_default.param": {}}
        parameter_editor._flight_controller.fc_parameters = {}

        # Act: Calculate reset time
        reset_time = parameter_editor._calculate_reset_time()

        # Assert: Minimal time (1 second) is used
        assert reset_time == 1

    def test_user_can_reset_and_reconnect_flight_controller(self, parameter_editor) -> None:
        """
        User can reset and reconnect to flight controller.

        GIVEN: A user has a connected flight controller
        WHEN: They reset and reconnect
        THEN: Reset should be performed with calculated time
        """
        # Arrange: Set up successful reset with boot delay in domain model
        parameter_editor._flight_controller.reset_and_reconnect.return_value = None
        brd_boot_delay_param = ArduPilotParameter(
            name="BRD_BOOT_DELAY",
            par_obj=Par(2000.0, ""),  # 2 seconds
            metadata={},
            default_par=Par(0.0, ""),
            fc_value=1000.0,  # 1 second
        )
        parameter_editor.current_step_parameters = {"BRD_BOOT_DELAY": brd_boot_delay_param}
        parameter_editor._flight_controller.fc_parameters = {"BRD_BOOT_DELAY": 1000}

        # Act: Reset and reconnect
        result = parameter_editor._reset_and_reconnect_flight_controller()

        # Assert: Reset was successful
        assert result is None
        parameter_editor._flight_controller.reset_and_reconnect.assert_called_once()
        args = parameter_editor._flight_controller.reset_and_reconnect.call_args[0]
        assert args[1] == 3  # Calculated sleep time

    def test_user_can_reset_with_custom_sleep_time(self, parameter_editor) -> None:
        """
        User can reset with custom sleep time override.

        GIVEN: A user specifies custom sleep time
        WHEN: They reset with custom time
        THEN: Custom time should be used instead of calculated
        """
        # Arrange: Set up reset with custom time
        parameter_editor._flight_controller.reset_and_reconnect.return_value = None
        custom_sleep_time = 10

        # Act: Reset with custom time
        parameter_editor._reset_and_reconnect_flight_controller(sleep_time=custom_sleep_time)

        # Assert: Custom time was used
        args = parameter_editor._flight_controller.reset_and_reconnect.call_args[0]
        assert args[1] == custom_sleep_time

    def test_user_handles_reset_failure(self, parameter_editor) -> None:
        """
        User handles reset failure gracefully.

        GIVEN: A reset operation that fails
        WHEN: User attempts reset
        THEN: Error message should be returned
        """
        # Arrange: Set up failed reset
        error_message = "Reset failed due to connection error"
        parameter_editor._flight_controller.reset_and_reconnect.return_value = error_message

        # Act: Attempt reset
        result = parameter_editor._reset_and_reconnect_flight_controller()

        # Assert: Error message returned
        assert result == error_message

    def test_user_can_reset_all_flight_controller_parameters_to_defaults(self, parameter_editor) -> None:
        """
        Reset all flight-controller parameters to their factory defaults.

        GIVEN a connected flight controller that accepts the reset command
        WHEN the parameter editor resets all parameters to defaults
        THEN the reset succeeds without showing an error.
        """
        parameter_editor._flight_controller.reset_all_parameters_to_default_and_reconnect.return_value = (True, "")
        parameter_editor.download_flight_controller_parameters = MagicMock(return_value=({"P1": 1.0}, ParDict()))
        show_error = MagicMock()
        progress_callback = MagicMock()
        get_download_progress_callback = MagicMock()

        result = parameter_editor.reset_all_parameters_to_default(
            show_error,
            progress_callback,
            get_download_progress_callback,
        )

        assert result is True
        parameter_editor._flight_controller.reset_all_parameters_to_default_and_reconnect.assert_called_once_with(
            progress_callback,
        )
        parameter_editor.download_flight_controller_parameters.assert_called_once_with(
            get_download_progress_callback, persist_project_state=True
        )
        show_error.assert_not_called()

    def test_project_reset_still_updates_downloaded_defaults(self, parameter_editor, tmp_path: Path) -> None:
        """
        Preserve default-value persistence for normal AMC resets.

        GIVEN: An AMC project and a connected controller with new defaults
        WHEN: The user resets the controller using the default workflow
        THEN: The downloaded defaults are passed to the project defaults writer.
        """
        defaults = ParDict({"ROLL_P": Par(0.1)})
        parameter_editor._local_filesystem.vehicle_dir = str(tmp_path)
        parameter_editor._flight_controller.reset_all_parameters_to_default_and_reconnect.return_value = (True, "")
        parameter_editor._flight_controller.download_params.return_value = ({"ROLL_P": 0.1}, defaults)
        show_error = MagicMock()

        assert parameter_editor.reset_all_parameters_to_default(show_error) is True

        parameter_editor._local_filesystem.write_param_default_values_to_file.assert_called_once_with(defaults)
        show_error.assert_not_called()

    def test_user_is_informed_when_resetting_all_parameters_fails(self, parameter_editor) -> None:
        """Report an error when the flight controller rejects the default reset command."""
        error_message = "Reset failed"
        parameter_editor._flight_controller.reset_all_parameters_to_default_and_reconnect.return_value = (False, error_message)
        show_error = MagicMock()

        result = parameter_editor.reset_all_parameters_to_default(show_error)

        assert result is False
        show_error.assert_called_once_with("ArduPilot methodic configurator", error_message)
        parameter_editor._flight_controller.reset_all_parameters_to_default.assert_not_called()


class TestFileCopyWorkflows:
    """Test file copy and FC value workflows."""

    def test_user_can_check_if_fc_values_should_be_copied(self, parameter_editor) -> None:
        """
        User can check if FC values should be copied to file.

        GIVEN: A file that requires external tool changes
        WHEN: User checks if values should be copied
        THEN: Copy requirement and parameters should be returned
        """
        # Arrange: Set up file with auto_changed_by and populate domain model
        selected_file = "test_file.param"
        parameter_editor._local_filesystem.auto_changed_by.return_value = "Mission Planner"
        parameter_editor._flight_controller.fc_parameters = {"PARAM1": 1.0, "PARAM2": 2.0}

        # Populate domain model with parameters for this file
        param1 = ArduPilotParameter(
            name="PARAM1",
            par_obj=Par(0.0, ""),
            metadata={},
            default_par=Par(0.0, ""),
            fc_value=1.0,
        )
        param3 = ArduPilotParameter(
            name="PARAM3",
            par_obj=Par(3.0, ""),
            metadata={},
            default_par=Par(0.0, ""),
            fc_value=None,
        )
        parameter_editor.current_step_parameters = {"PARAM1": param1, "PARAM3": param3}

        # Act: Check if should copy
        should_copy, relevant_params, auto_changed_by = parameter_editor._should_copy_fc_values_to_file(selected_file)

        # Assert: Copy needed with relevant parameters
        assert should_copy is True
        assert auto_changed_by == "Mission Planner"
        assert relevant_params == {"PARAM1": 1.0}  # Only PARAM1 is in both FC and domain model

    def test_user_handles_no_auto_changed_by_requirement(self, parameter_editor) -> None:
        """
        User handles files that don't require external changes.

        GIVEN: A file that doesn't require auto_changed_by
        WHEN: User checks if values should be copied
        THEN: No copy should be needed
        """
        # Arrange: Set up file without auto_changed_by
        selected_file = "test_file.param"
        parameter_editor._local_filesystem.auto_changed_by.return_value = None

        # Act: Check if should copy
        should_copy, relevant_params, auto_changed_by = parameter_editor._should_copy_fc_values_to_file(selected_file)

        # Assert: No copy needed
        assert should_copy is False
        assert relevant_params is None
        assert auto_changed_by is None

    def test_user_can_update_parameters_from_fc_values(self, parameter_editor) -> None:
        """
        User can update in-memory parameters from FC values.

        GIVEN: A user has relevant FC parameters to copy that exist in current_step_parameters
        WHEN: They call update_parameters_from_fc_values
        THEN: The in-memory parameter values should be updated and the result counts both updates
        """
        # Arrange (Given): Set up parameters in current_step_parameters
        param1 = ArduPilotParameter(
            name="PARAM1",
            par_obj=Par(0.0, ""),
            metadata={},
            default_par=Par(0.0, ""),
            fc_value=1.0,
        )
        param2 = ArduPilotParameter(
            name="PARAM2",
            par_obj=Par(0.0, ""),
            metadata={},
            default_par=Par(0.0, ""),
            fc_value=2.0,
        )
        parameter_editor.current_step_parameters = {"PARAM1": param1, "PARAM2": param2}
        relevant_params = {"PARAM1": 1.0, "PARAM2": 2.0}

        # Act (When): Update parameters from FC values
        result = parameter_editor.update_parameters_from_fc_values(relevant_params)

        # Assert (Then): In-memory values were updated
        assert result == FcParameterCopyResult(copied=2)
        assert param1.get_new_value() == pytest.approx(1.0)
        assert param2.get_new_value() == pytest.approx(2.0)

    def test_user_can_update_the_current_step_from_fc_values(self, parameter_editor) -> None:
        """
        A calibration readback updates the active step's new values from the FC.

        GIVEN: The active step contains parameters with freshly downloaded FC values
        WHEN: The current step is synchronized with those values
        THEN: The active parameters contain the downloaded values
        """
        param = ArduPilotParameter(
            name="PARAM1",
            par_obj=Par(0.0, ""),
            metadata={},
            default_par=Par(0.0, ""),
            fc_value=1.0,
        )
        parameter_editor.current_step_parameters = {"PARAM1": param}
        parameter_editor._flight_controller.fc_parameters = {"PARAM1": 3.5}

        result = parameter_editor.update_parameters_from_fc_values()

        assert result == FcParameterCopyResult(copied=1)
        assert param.get_new_value() == pytest.approx(3.5)

    def test_user_sees_ui_updated_when_copying_fc_values_to_current_file(self, parameter_editor) -> None:
        """
        User sees the in-memory parameters updated immediately when copying FC values.

        GIVEN: A user has a configuration step open with parameters different from FC values
        WHEN: They copy current FC values to update in-memory parameters
        THEN: The underlying ArduPilotParameter values should be updated immediately
        AND: Parameters remain dirty until saved to disk (via upload or skip)
        """
        # Arrange (Given): Set current file and in-memory parameters
        selected_file = "test_file.param"
        parameter_editor.current_file = selected_file

        # Create ArduPilotParameter instances with different initial values
        param1 = ArduPilotParameter(
            name="PARAM1",
            par_obj=Par(0.0, ""),
            metadata={},
            default_par=Par(0.0, ""),
            fc_value=1.0,
        )
        param2 = ArduPilotParameter(
            name="PARAM2",
            par_obj=Par(0.0, ""),
            metadata={},
            default_par=Par(0.0, ""),
            fc_value=2.0,
        )
        parameter_editor.current_step_parameters = {"PARAM1": param1, "PARAM2": param2}

        # FC values that will be copied
        relevant_params = {"PARAM1": 1.0, "PARAM2": 2.0}

        # Act (When): Copy FC values into in-memory parameters
        result = parameter_editor._update_parameters_from_fc_values(relevant_params)

        # Assert (Then):
        # 1) Method reports success
        assert result == FcParameterCopyResult(copied=2)

        # 2) In-memory ArduPilotParameter values were updated to match FC values
        assert param1.get_new_value() == pytest.approx(1.0)
        assert param2.get_new_value() == pytest.approx(2.0)

        # 3) Parameters remain dirty (not saved to file yet)
        # They will be saved when user uploads to FC or skips to next file
        assert param1.is_dirty is True
        assert param2.is_dirty is True

    def test_user_handles_failed_copy_operation(self, parameter_editor) -> None:
        """
        User handles failed copy operation.

        GIVEN: A copy operation that fails
        WHEN: User attempts to copy values
        THEN: The result should count the failed copy
        """
        # Arrange: Set up failed copy - current_step_parameters is empty by default
        # so trying to copy PARAM1 will fail because it doesn't exist in current_step_parameters
        relevant_params = {"PARAM1": 1.0}

        # Act: Attempt copy
        result = parameter_editor._update_parameters_from_fc_values(relevant_params)

        # Assert: Copy failed
        assert result == FcParameterCopyResult(failed=1)

    def test_partial_update_when_some_params_fail(self, parameter_editor) -> None:
        """
        User gets partial success when some parameters fail to update.

        GIVEN: Multiple FC parameters where some exist and some don't in current_step_parameters
        WHEN: They attempt to update all parameters from FC values
        THEN: Only valid parameters should be updated and method returns True if at least one succeeds
        """
        # Arrange: Set up mixed scenario
        param1 = ArduPilotParameter(
            name="PARAM1",
            par_obj=Par(0.0, ""),
            metadata={},
            default_par=Par(0.0, ""),
            fc_value=1.0,
        )
        param2 = ArduPilotParameter(
            name="PARAM2",
            par_obj=Par(0.0, ""),
            metadata={},
            default_par=Par(0.0, ""),
            fc_value=2.0,
        )
        # Only PARAM1 and PARAM2 exist, PARAM3 will fail
        parameter_editor.current_step_parameters = {"PARAM1": param1, "PARAM2": param2}
        relevant_params = {"PARAM1": 1.0, "PARAM2": 2.0, "PARAM3": 3.0}

        # Act: Attempt to update all parameters
        result = parameter_editor._update_parameters_from_fc_values(relevant_params)

        # Assert: Partial success
        assert result == FcParameterCopyResult(copied=2, failed=1)
        assert param1.get_new_value() == pytest.approx(1.0)
        assert param2.get_new_value() == pytest.approx(2.0)
        # PARAM3 was logged as error but didn't prevent other updates

    def test_updated_values_visible_in_subsequent_operations(self, parameter_editor) -> None:
        """
        User can see updated values persist in memory for subsequent operations.

        GIVEN: Parameters have been updated from FC values
        WHEN: User performs subsequent operations that read parameter values
        THEN: The updated values should be visible and persist
        """
        # Arrange: Set up parameters and update them
        param1 = ArduPilotParameter(
            name="PARAM1",
            par_obj=Par(0.0, "original comment"),
            metadata={},
            default_par=Par(0.0, ""),
            fc_value=5.0,
        )
        parameter_editor.current_step_parameters = {"PARAM1": param1}
        relevant_params = {"PARAM1": 5.0}

        # Act: Update from FC values
        parameter_editor._update_parameters_from_fc_values(relevant_params)

        # Verify immediate visibility
        assert param1.get_new_value() == pytest.approx(5.0)

        # Act: Simulate subsequent operation - get parameters as dict
        param_dict = {"PARAM1": Par(param1.get_new_value(), param1.change_reason)}

        # Assert: Updated value is visible in subsequent operations
        assert param_dict["PARAM1"].value == pytest.approx(5.0)
        assert param1.is_dirty is True  # Still dirty until saved to disk


class TestUploadSelectionResetOnFileChange:
    """Upload choices made for one configuration file must not carry over to another."""

    @staticmethod
    def _callbacks() -> dict[str, MagicMock]:
        return {
            "handle_imu_temp_cal": MagicMock(),
            "handle_copy_fc_values": MagicMock(return_value="continue"),
            "handle_upload_file": MagicMock(return_value=True),
            "ask_confirmation": MagicMock(return_value=True),
            "show_error": MagicMock(),
            "show_info": MagicMock(),
        }

    def test_switching_to_another_file_resets_upload_choices(self, parameter_editor) -> None:
        """
        Switching files restores the default upload selection.

        GIVEN: The user unchecked a parameter in the open file
        WHEN: The user switches to a different configuration file
        THEN: The parameter is selected for upload again by default
        """
        parameter_editor.current_file = "10_step.param"
        parameter_editor.upload_selection.set("PARAM", selected=False)
        parameter_editor._handle_file_jump_workflow = MagicMock(return_value="11_next.param")
        parameter_editor._repopulate_configuration_step_parameters = MagicMock(return_value=([], []))

        with patch.object(parameter_editor, "_download_files_for_step"):
            parameter_editor.handle_param_file_change_workflow(
                "11_next.param", forced=False, gui_complexity="advanced", auto_open_documentation=False, **self._callbacks()
            )

        assert parameter_editor.upload_selection.get("PARAM", None, True)

    def test_reloading_the_same_file_keeps_upload_choices(self, parameter_editor) -> None:
        """
        A forced reload of the same file keeps the user's upload choices.

        GIVEN: The user unchecked a parameter in the open file
        WHEN: The same file is reloaded with the forced flag
        THEN: The parameter stays unselected for upload
        """
        parameter_editor.current_file = "10_step.param"
        parameter_editor.upload_selection.set("PARAM", selected=False)
        parameter_editor._handle_file_jump_workflow = MagicMock(return_value="10_step.param")
        parameter_editor._repopulate_configuration_step_parameters = MagicMock(return_value=([], []))

        with patch.object(parameter_editor, "_download_files_for_step"):
            parameter_editor.handle_param_file_change_workflow(
                "10_step.param", forced=True, gui_complexity="advanced", auto_open_documentation=False, **self._callbacks()
            )

        assert not parameter_editor.upload_selection.get("PARAM", None, True)


class TestFileNavigationWorkflows:
    """Test file navigation and jump options workflows."""

    @pytest.mark.parametrize(
        ("stop", "destination"),
        [
            ("02_missing.param", "05_finish.param"),
            ("03_stop.param", "03_stop.param"),
            ("03_stop.param", "01_start.param"),
            ("03_stop.param", "06_missing.param"),
        ],
    )
    def test_incomplete_or_looping_shortcut_keeps_the_current_step(
        self, parameter_editor: ParameterEditor, mock_local_filesystem: MagicMock, stop: str, destination: str
    ) -> None:
        """GIVEN a missing stop or a loop, WHEN simple mode selects the shortcut, THEN the user stays at the start."""
        mock_local_filesystem.file_parameters = dict.fromkeys(["01_start.param", "03_stop.param", "05_finish.param"])
        mock_local_filesystem.jump_possible.return_value = {stop: {"message": "Skip?", "continue_to": destination}}

        assert parameter_editor._handle_file_jump_workflow("01_start.param", "simple", MagicMock()) == "01_start.param"

    def test_reloading_shortcut_stop_preserves_the_accepted_route(
        self, parameter_editor: ParameterEditor, mock_local_filesystem: MagicMock
    ) -> None:
        """GIVEN a stop with its own shortcut, WHEN reloading in simple mode, THEN stay until the user advances."""
        start, stop, other, finish = "01_start.param", "02_stop.param", "03_other.param", "04_finish.param"
        mock_local_filesystem.file_parameters = dict.fromkeys([start, stop, other, finish])
        mock_local_filesystem.jump_possible.return_value = {stop: {"message": "Skip?", "continue_to": finish}}
        assert parameter_editor._handle_file_jump_workflow(start, "simple", MagicMock()) == stop

        mock_local_filesystem.jump_possible.return_value = {other: "Visit another step?"}

        assert parameter_editor._handle_file_jump_workflow(stop, "simple", MagicMock()) == stop
        assert parameter_editor.get_next_non_optional_file(stop) == finish

    def test_user_can_decline_one_shortcut_and_accept_another(
        self, parameter_editor: ParameterEditor, mock_local_filesystem: MagicMock
    ) -> None:
        """GIVEN two shortcut options, WHEN the user accepts the second, THEN it determines the next file."""
        selected_file = "01_setup.param"
        mock_local_filesystem.jump_possible.return_value = {"02_advanced.param": "Next step", "00_default.param": "Go back"}
        mock_local_filesystem.file_parameters = dict.fromkeys([selected_file, "02_advanced.param", "00_default.param"])
        confirm = MagicMock(side_effect=[False, True])

        assert parameter_editor._handle_file_jump_workflow(selected_file, "normal", confirm) == "00_default.param"
        assert [args.args[1] for args in confirm.call_args_list] == ["Next step", "Go back"]

    @pytest.mark.parametrize(
        ("later_files", "expected"),
        [
            (["70_everyday_use.param", "64_position_controller.param"], "64_position_controller.param"),
            ([], "52_barometer_compensation.param"),
        ],
    )
    def test_jump_to_a_file_the_project_does_not_have_leads_to_the_next_file(
        self, parameter_editor: ParameterEditor, mock_local_filesystem: MagicMock, later_files: list[str], expected: str
    ) -> None:
        """
        A project created before a step existed can still skip the optional steps.

        GIVEN: A jump to a step whose file is missing in the project
        WHEN: The user accepts the shortcut if offered
        THEN: The jump leads to the next existing file, or is not offered if there is none
        """
        selected_file = "52_barometer_compensation.param"
        mock_local_filesystem.jump_possible.return_value = {"62_range_finder.param": "Jump to 62?"}
        mock_local_filesystem.file_parameters = dict.fromkeys([selected_file, *later_files])
        confirm = MagicMock(return_value=True)

        assert parameter_editor._handle_file_jump_workflow(selected_file, "normal", confirm) == expected
        if later_files:
            confirm.assert_called_once_with("Skip some steps?", f"Skip to {expected}?")
        else:
            confirm.assert_not_called()


class TestFileDownloadWorkflows:
    """Test file download workflows."""

    @patch("ardupilot_methodic_configurator.data_model_parameter_editor.download_file_from_url")
    def test_filesystem_error_during_download_does_not_skip_later_files(self, mock_download, parameter_editor) -> None:
        """
        An inaccessible download destination does not abort the whole step.

        GIVEN: Creating the first download's parent directory raises OSError
        WHEN: The step also requests another file
        THEN: The first failure is displayed and the second download is attempted
        """
        fs = parameter_editor._local_filesystem
        fs.get_download_files.side_effect = None
        fs.get_download_files.return_value = [("https://example.com/a", "a.lua"), ("https://example.com/b", "b.lua")]
        fs.vehicle_configuration_file_exists.return_value = False
        mock_download.side_effect = [PermissionError("destination is read-only"), True]
        error = MagicMock()

        parameter_editor._download_files_for_step("step.param", MagicMock(return_value=True), error)

        error.assert_called_once()
        assert mock_download.call_args_list[-1] == call("https://example.com/b", "b.lua")

    @pytest.mark.parametrize("declined", [True, False])
    @patch("ardupilot_methodic_configurator.data_model_parameter_editor.download_file_from_url")
    def test_download_problem_does_not_skip_later_files(self, mock_download, parameter_editor, declined) -> None:
        """Declining or failing one download leaves subsequent downloads available."""
        fs = parameter_editor._local_filesystem
        fs.get_download_files.side_effect = None
        fs.get_download_files.return_value = [("https://example.com/a", "a.lua"), ("https://example.com/b", "b.lua")]
        fs.vehicle_configuration_file_exists.return_value = False
        confirm = MagicMock(side_effect=[not declined, True])
        mock_download.side_effect = [True] if declined else [False, True]
        error = MagicMock()

        parameter_editor._download_files_for_step("step.param", confirm, error)
        assert confirm.call_count == 2
        assert mock_download.call_args_list[-1] == call("https://example.com/b", "b.lua")
        assert error.call_count == (0 if declined else 1)

    @patch("ardupilot_methodic_configurator.data_model_parameter_editor.download_file_from_url")
    def test_user_can_download_file_successfully(self, mock_download, parameter_editor) -> None:
        """
        User can download file using workflow pattern.

        GIVEN: A file that can be downloaded
        WHEN: User initiates download workflow
        THEN: File should be downloaded successfully
        """
        # Arrange: Set up download scenario
        selected_file = "firmware.bin"
        parameter_editor._local_filesystem.get_download_url_and_local_filename.return_value = (
            "https://example.com/firmware.bin",
            "firmware.bin",
        )
        parameter_editor._local_filesystem.vehicle_configuration_file_exists.return_value = False
        mock_download.return_value = True  # Successful download

        # Mock callbacks
        mock_ask_confirmation = MagicMock(return_value=True)
        mock_show_error = MagicMock()

        # Act: Download file
        parameter_editor._download_files_for_step(selected_file, mock_ask_confirmation, mock_show_error)

        # Assert: Download successful
        mock_show_error.assert_not_called()
        mock_download.assert_called_once_with("https://example.com/firmware.bin", "firmware.bin")

    @patch("ardupilot_methodic_configurator.data_model_parameter_editor.download_file_from_url")
    def test_multiple_downloads_skip_existing_file(self, mock_download, parameter_editor) -> None:
        """Every absent file is downloaded, even when an earlier one already exists."""
        fs = parameter_editor._local_filesystem
        fs.get_download_files.side_effect = None
        fs.get_download_files.return_value = [("https://example.com/a", "a.lua"), ("https://example.com/b", "b.lua")]
        fs.vehicle_configuration_file_exists.side_effect = [True, False]
        mock_download.return_value = True
        confirm = MagicMock(return_value=True)

        parameter_editor._download_files_for_step("step.param", confirm, MagicMock())
        mock_download.assert_called_once_with("https://example.com/b", "b.lua")
        confirm.assert_called_once()

    @patch("ardupilot_methodic_configurator.data_model_parameter_editor.download_file_from_url")
    def test_zero_byte_download_is_requested_again(self, mock_download, parameter_editor, tmp_path) -> None:
        """An empty local script must not suppress a fresh download prompt."""
        empty_file = tmp_path / "empty.lua"
        empty_file.touch()
        fs = parameter_editor._local_filesystem
        fs.get_download_files.side_effect = None
        fs.get_download_files.return_value = [("https://example.com/empty.lua", str(empty_file))]
        fs.vehicle_configuration_file_exists.side_effect = lambda path: Path(path).is_file() and Path(path).stat().st_size > 0
        mock_download.return_value = True
        confirm = MagicMock(return_value=True)

        parameter_editor._download_files_for_step("step.param", confirm, MagicMock())
        confirm.assert_called_once()
        mock_download.assert_called_once_with("https://example.com/empty.lua", str(empty_file))


class TestFileUploadWorkflows:
    """Test file upload workflows."""

    def test_upload_confirmation_cannot_reenter_editor_workflow(self, parameter_editor) -> None:
        """
        The editor retains batch ownership across confirmation dialogs.

        GIVEN: An upload confirmation dispatches another editor upload request
        WHEN: The first batch is awaiting confirmation
        THEN: The nested request cannot preflight or upload any file
        AND: The outer upload succeeds
        """
        fs = parameter_editor._local_filesystem
        fc = parameter_editor._flight_controller
        fs.get_upload_files.side_effect = None
        fs.get_upload_files.return_value = [("a.lua", "/APM/Scripts/a.lua")]
        fs.get_download_files.side_effect = None
        fs.get_download_files.return_value = []
        fs.vehicle_configuration_file_size.side_effect = None
        fs.vehicle_configuration_file_size.return_value = 12
        fc.master = True

        def confirm(_title: str, _message: str) -> bool:
            with pytest.raises(RuntimeError, match="already in progress"):
                parameter_editor.should_upload_file_to_fc_workflow(
                    "step.param", MagicMock(return_value=True), MagicMock(), MagicMock(), MagicMock()
                )
            return True

        assert parameter_editor.should_upload_file_to_fc_workflow("step.param", confirm, MagicMock(), MagicMock(), MagicMock())
        fc.check_file_upload.assert_called_once()
        fc.upload_file_if_needed.assert_called_once()

    def test_declined_download_is_not_reported_as_upload_failure(self, parameter_editor) -> None:
        """A missing upload file whose download was declined is skipped quietly."""
        fs = parameter_editor._local_filesystem
        fc = parameter_editor._flight_controller
        fs.get_download_files.side_effect = None
        fs.get_download_files.return_value = [("https://example.com/missing.lua", "missing.lua")]
        fs.get_upload_files.side_effect = None
        fs.get_upload_files.return_value = [
            ("missing.lua", "/APM/Scripts/missing.lua"),
            ("available.lua", "/APM/Scripts/available.lua"),
        ]
        fs.vehicle_configuration_file_exists.side_effect = lambda filename: filename == "available.lua"
        fc.master = True
        fc.check_file_upload.return_value = FileUploadCheckStatus.NEEDS_UPLOAD
        fc.upload_file_if_needed.return_value = FileUploadResult.UPLOADED
        download_confirmation = MagicMock(return_value=False)
        upload_confirmation = MagicMock(return_value=True)
        show_error = MagicMock()

        parameter_editor._download_files_for_step("step.param", download_confirmation, show_error)
        upload_succeeded = parameter_editor.should_upload_file_to_fc_workflow(
            "step.param", upload_confirmation, show_error, MagicMock(), MagicMock(return_value=None)
        )

        assert upload_succeeded
        show_error.assert_not_called()
        fc.check_file_upload.assert_called_once_with("/APM/Scripts/available.lua", "available.lua")
        fc.upload_file_if_needed.assert_called_once()
        assert fc.upload_file_if_needed.call_args.args[:2] == ("available.lua", "/APM/Scripts/available.lua")
        assert callable(fc.upload_file_if_needed.call_args.args[2])

    def test_empty_upload_file_is_rejected_while_later_files_can_upload(self, parameter_editor) -> None:
        """An empty script is reported explicitly without blocking a valid script."""
        fs = parameter_editor._local_filesystem
        fc = parameter_editor._flight_controller
        fs.get_download_files.side_effect = None
        fs.get_download_files.return_value = []
        fs.get_upload_files.side_effect = None
        fs.get_upload_files.return_value = [
            ("empty.lua", "/APM/Scripts/empty.lua"),
            ("available.lua", "/APM/Scripts/available.lua"),
        ]
        fs.vehicle_configuration_file_size.side_effect = [0, 10]
        fc.master = True
        fc.check_file_upload.return_value = FileUploadCheckStatus.NEEDS_UPLOAD
        fc.upload_file_if_needed.return_value = FileUploadResult.UPLOADED
        error = MagicMock()

        result = parameter_editor.should_upload_file_to_fc_workflow(
            "step.param", MagicMock(return_value=True), error, MagicMock(), MagicMock(return_value=None)
        )

        assert result is False
        assert "empty" in error.call_args_list[0].args[1].lower()
        fc.check_file_upload.assert_called_once_with("/APM/Scripts/available.lua", "available.lua")
        fc.upload_file_if_needed.assert_called_once()
        assert fc.upload_file_if_needed.call_args.args[:2] == ("available.lua", "/APM/Scripts/available.lua")
        assert callable(fc.upload_file_if_needed.call_args.args[2])

    @pytest.mark.parametrize("problem", ["missing", "unknown", "failed"])
    def test_one_unavailable_upload_does_not_block_the_next(self, parameter_editor, problem) -> None:
        """Each file is checked independently without overwriting unverifiable remote files."""
        fs = parameter_editor._local_filesystem
        fc = parameter_editor._flight_controller
        fs.get_upload_files.side_effect = None
        fs.get_upload_files.return_value = [("a.lua", "/APM/Scripts/a.lua"), ("b.lua", "/APM/Scripts/b.lua")]
        fs.vehicle_configuration_file_exists.side_effect = [problem != "missing", True]
        fc.master = True
        fc.check_file_upload.side_effect = (
            [FileUploadCheckStatus.VERIFICATION_FAILED, FileUploadCheckStatus.NEEDS_UPLOAD]
            if problem == "unknown"
            else [FileUploadCheckStatus.NEEDS_UPLOAD, FileUploadCheckStatus.NEEDS_UPLOAD]
        )
        upload_results = (
            [FileUploadResult.UPLOAD_FAILED, FileUploadResult.UPLOADED] if problem == "failed" else [FileUploadResult.UPLOADED]
        )

        def upload_with_progress(_local: str, _remote: str, callback: Callable[[int, int], None] | None) -> FileUploadResult:
            if callback is not None:
                callback(50, 100)
            return upload_results.pop(0)

        fc.upload_file_if_needed.side_effect = upload_with_progress
        confirm = MagicMock(return_value=True)
        error, warning = MagicMock(), MagicMock()
        progress_factory = MagicMock(return_value=None)

        assert not parameter_editor.should_upload_file_to_fc_workflow("step.param", confirm, error, warning, progress_factory)
        final_upload = fc.upload_file_if_needed.call_args_list[-1]
        assert final_upload.args[:2] == ("b.lua", "/APM/Scripts/b.lua")
        assert callable(final_upload.args[2])
        if problem != "failed":
            fc.upload_file_if_needed.assert_called_once()
        assert error.call_count == (0 if problem == "unknown" else 1)
        assert warning.call_count == (1 if problem == "unknown" else 0)
        assert progress_factory.call_count == (2 if problem == "failed" else 1)

    def test_user_can_upload_file_workflow_success(self, parameter_editor) -> None:
        """
        User can successfully complete file upload workflow.

        GIVEN: A file to upload and all conditions are met
        WHEN: User runs upload workflow
        THEN: File should be uploaded successfully
        """
        # Arrange: Set up successful upload scenario
        selected_file = "config.param"
        local_filename = "config.param"
        remote_filename = "config.param"

        parameter_editor._local_filesystem.get_upload_local_and_remote_filenames.return_value = (
            local_filename,
            remote_filename,
        )
        parameter_editor._local_filesystem.vehicle_configuration_file_exists.return_value = True
        parameter_editor._flight_controller.master = True  # FC connected

        def upload_with_progress(_local: str, _remote: str, callback: Callable[[int, int], None] | None) -> FileUploadResult:
            if callback is not None:
                callback(50, 100)
            return FileUploadResult.UPLOADED

        parameter_editor._flight_controller.upload_file_if_needed.side_effect = upload_with_progress

        ask_confirmation = MagicMock(return_value=True)
        show_error = MagicMock()
        show_warning = MagicMock()
        progress_callback = MagicMock()
        get_progress_callback = MagicMock(return_value=progress_callback)

        # Act: Run upload workflow
        result = parameter_editor.should_upload_file_to_fc_workflow(
            selected_file, ask_confirmation, show_error, show_warning, get_progress_callback
        )

        # Assert: Upload successful
        assert result is True
        ask_confirmation.assert_called_once()
        upload_call = parameter_editor._flight_controller.upload_file_if_needed.call_args
        assert upload_call.args[:2] == (local_filename, remote_filename)
        assert callable(upload_call.args[2])
        progress_callback.assert_called_once_with(50, 100)
        show_error.assert_not_called()
        show_warning.assert_not_called()

    def test_multiple_uploads_allow_individual_confirmation(self, parameter_editor) -> None:
        """Declining one script does not prevent uploading the next."""
        fs = parameter_editor._local_filesystem
        fs.get_upload_files.side_effect = None
        fs.get_upload_files.return_value = [("a.lua", "/APM/Scripts/a.lua"), ("b.lua", "/APM/Scripts/b.lua")]
        fs.vehicle_configuration_file_exists.return_value = True
        parameter_editor._flight_controller.master = True

        def upload_with_progress(_local: str, _remote: str, callback: Callable[[int, int], None] | None) -> FileUploadResult:
            if callback is not None:
                callback(50, 100)
            return FileUploadResult.UPLOADED

        parameter_editor._flight_controller.upload_file_if_needed.side_effect = upload_with_progress
        confirm = MagicMock(side_effect=[False, True])
        progress = MagicMock()
        progress_factory = MagicMock(return_value=progress)

        assert parameter_editor.should_upload_file_to_fc_workflow(
            "step.param", confirm, MagicMock(), MagicMock(), progress_factory
        )
        assert confirm.call_count == 2
        upload_call = parameter_editor._flight_controller.upload_file_if_needed.call_args
        assert upload_call.args[:2] == ("b.lua", "/APM/Scripts/b.lua")
        assert callable(upload_call.args[2])
        progress.assert_called_once_with(50, 100)
        progress_factory.assert_called_once()

    def test_matching_remote_file_skips_upload_prompt(self, parameter_editor) -> None:
        """Only a missing or CRC-mismatched script needs user confirmation."""
        fc = parameter_editor._flight_controller
        fs = parameter_editor._local_filesystem
        fs.get_upload_files.side_effect = None
        fs.get_upload_files.return_value = [("a.lua", "/APM/Scripts/a.lua"), ("b.lua", "/APM/Scripts/b.lua")]
        fs.vehicle_configuration_file_exists.return_value = True
        fc.master = True
        fc.check_file_upload.side_effect = [FileUploadCheckStatus.ALREADY_CURRENT, FileUploadCheckStatus.NEEDS_UPLOAD]
        fc.upload_file_if_needed.return_value = FileUploadResult.UPLOADED
        confirm = MagicMock(return_value=True)

        assert parameter_editor.should_upload_file_to_fc_workflow(
            "step.param", confirm, MagicMock(), MagicMock(), MagicMock(return_value=None)
        )
        assert fc.check_file_upload.call_count == 2
        confirm.assert_called_once()
        upload_call = fc.upload_file_if_needed.call_args
        assert upload_call.args[:2] == ("b.lua", "/APM/Scripts/b.lua")
        assert callable(upload_call.args[2])

    def test_file_that_becomes_current_after_confirmation_is_not_reuploaded(self, parameter_editor) -> None:
        """The backend's final preflight can safely skip a now-unnecessary upload."""
        fs = parameter_editor._local_filesystem
        fc = parameter_editor._flight_controller
        fs.get_upload_files.side_effect = None
        fs.get_upload_files.return_value = [("a.lua", "/APM/Scripts/a.lua")]
        fs.vehicle_configuration_file_exists.return_value = True
        fc.master = True
        fc.check_file_upload.return_value = FileUploadCheckStatus.NEEDS_UPLOAD
        fc.upload_file_if_needed.return_value = FileUploadResult.ALREADY_CURRENT
        confirm = MagicMock(return_value=True)
        error, warning = MagicMock(), MagicMock()
        progress_factory = MagicMock()

        result = parameter_editor.should_upload_file_to_fc_workflow("step.param", confirm, error, warning, progress_factory)

        assert result
        confirm.assert_called_once()
        upload_call = fc.upload_file_if_needed.call_args
        assert upload_call.args[:2] == ("a.lua", "/APM/Scripts/a.lua")
        assert callable(upload_call.args[2])
        error.assert_not_called()
        warning.assert_not_called()
        progress_factory.assert_not_called()

    def test_unknown_remote_crc_does_not_prompt_or_overwrite(self, parameter_editor) -> None:
        """Communication failures are not evidence that a file differs."""
        fc = parameter_editor._flight_controller
        parameter_editor._local_filesystem.get_upload_local_and_remote_filenames.return_value = (
            "a.lua",
            "/APM/Scripts/a.lua",
        )
        parameter_editor._local_filesystem.vehicle_configuration_file_exists.return_value = True
        fc.master = True
        fc.check_file_upload.return_value = FileUploadCheckStatus.VERIFICATION_FAILED
        confirm = MagicMock()
        warning = MagicMock()

        assert not parameter_editor.should_upload_file_to_fc_workflow("step.param", confirm, MagicMock(), warning, MagicMock())
        warning.assert_called_once()
        confirm.assert_not_called()
        fc.upload_file_if_needed.assert_not_called()

    def test_user_can_decline_file_upload_workflow(self, parameter_editor) -> None:
        """
        User can decline file upload in workflow.

        GIVEN: A file to upload but user declines
        WHEN: User runs upload workflow and declines
        THEN: No upload should occur but workflow succeeds
        """
        # Arrange: Set up decline scenario
        selected_file = "config.param"
        local_filename = "config.param"
        remote_filename = "config.param"

        parameter_editor._local_filesystem.get_upload_local_and_remote_filenames.return_value = (
            local_filename,
            remote_filename,
        )
        parameter_editor._local_filesystem.vehicle_configuration_file_exists.return_value = True
        parameter_editor._flight_controller.master = True  # FC connected

        ask_confirmation = MagicMock(return_value=False)
        show_error = MagicMock()
        show_warning = MagicMock()
        get_progress_callback = MagicMock(return_value=MagicMock())

        # Act: Run upload workflow with user declining
        result = parameter_editor.should_upload_file_to_fc_workflow(
            selected_file, ask_confirmation, show_error, show_warning, get_progress_callback
        )

        # Assert: Workflow succeeds but no upload
        assert result is True
        ask_confirmation.assert_called_once()
        parameter_editor._flight_controller.upload_file_if_needed.assert_not_called()
        show_error.assert_not_called()
        show_warning.assert_not_called()

    def test_user_sees_error_when_upload_file_workflow_fails(self, parameter_editor) -> None:
        """
        User sees error when file upload workflow fails.

        GIVEN: A file to upload but upload fails
        WHEN: User runs upload workflow and upload fails
        THEN: Error should be shown and workflow fails
        """
        # Arrange: Set up upload failure scenario
        selected_file = "config.param"
        local_filename = "config.param"
        remote_filename = "config.param"

        parameter_editor._local_filesystem.get_upload_local_and_remote_filenames.return_value = (
            local_filename,
            remote_filename,
        )
        parameter_editor._local_filesystem.vehicle_configuration_file_exists.return_value = True
        parameter_editor._flight_controller.master = True  # FC connected
        parameter_editor._flight_controller.upload_file_if_needed.return_value = FileUploadResult.UPLOAD_FAILED

        ask_confirmation = MagicMock(return_value=True)
        show_error = MagicMock()
        show_warning = MagicMock()
        get_progress_callback = MagicMock(return_value=MagicMock())

        # Act: Run upload workflow with upload failure
        result = parameter_editor.should_upload_file_to_fc_workflow(
            selected_file, ask_confirmation, show_error, show_warning, get_progress_callback
        )

        # Assert: Workflow fails and error shown
        assert result is False
        ask_confirmation.assert_called_once()
        parameter_editor._flight_controller.upload_file_if_needed.assert_called_once()
        show_error.assert_called_once()
        show_warning.assert_not_called()

    def test_user_sees_warning_when_no_flight_controller_connection(self, parameter_editor) -> None:
        """
        User sees warning when no flight controller connection for upload.

        GIVEN: A file to upload but no FC connection
        WHEN: User runs upload workflow
        THEN: Warning should be shown and workflow fails
        """
        # Arrange: Set up no FC connection scenario
        selected_file = "config.param"
        local_filename = "config.param"
        remote_filename = "config.param"

        parameter_editor._local_filesystem.get_upload_local_and_remote_filenames.return_value = (
            local_filename,
            remote_filename,
        )
        parameter_editor._local_filesystem.vehicle_configuration_file_exists.return_value = True
        parameter_editor._flight_controller.master = None  # No FC connection

        ask_confirmation = MagicMock()
        show_error = MagicMock()
        show_warning = MagicMock()
        get_progress_callback = MagicMock(return_value=MagicMock())

        # Act: Run upload workflow without FC connection
        result = parameter_editor.should_upload_file_to_fc_workflow(
            selected_file, ask_confirmation, show_error, show_warning, get_progress_callback
        )

        # Assert: Workflow fails and warning shown
        assert result is False
        ask_confirmation.assert_not_called()
        parameter_editor._flight_controller.upload_file_if_needed.assert_not_called()
        show_error.assert_not_called()
        show_warning.assert_called_once()

    def test_user_sees_error_when_local_file_missing(self, parameter_editor) -> None:
        """
        User sees error when local file is missing for upload.

        GIVEN: A file to upload but local file doesn't exist
        WHEN: User runs upload workflow
        THEN: Error should be shown and workflow fails
        """
        # Arrange: Set up missing file scenario
        selected_file = "config.param"
        local_filename = "config.param"
        remote_filename = "config.param"

        parameter_editor._local_filesystem.get_upload_local_and_remote_filenames.return_value = (
            local_filename,
            remote_filename,
        )
        parameter_editor._local_filesystem.vehicle_configuration_file_exists.return_value = False
        parameter_editor._flight_controller.master = None  # No FC connection (but file missing is checked first)

        ask_confirmation = MagicMock()
        show_error = MagicMock()
        show_warning = MagicMock()
        get_progress_callback = MagicMock(return_value=MagicMock())

        # Act: Run upload workflow with missing file
        result = parameter_editor.should_upload_file_to_fc_workflow(
            selected_file, ask_confirmation, show_error, show_warning, get_progress_callback
        )

        # Assert: Workflow fails and error shown
        assert result is False
        ask_confirmation.assert_not_called()
        parameter_editor._flight_controller.upload_file_if_needed.assert_not_called()
        show_error.assert_called_once()
        show_warning.assert_not_called()

    def test_user_continues_when_no_upload_needed(self, parameter_editor) -> None:
        """
        User can continue when no upload is needed.

        GIVEN: No file to upload (no upload info)
        WHEN: User runs upload workflow
        THEN: Workflow should succeed without any actions
        """
        # Arrange: Set up no upload needed scenario
        selected_file = "config.param"

        parameter_editor._local_filesystem.get_upload_local_and_remote_filenames.return_value = (None, None)

        ask_confirmation = MagicMock()
        show_error = MagicMock()
        show_warning = MagicMock()
        get_progress_callback = MagicMock(return_value=MagicMock())

        # Act: Run upload workflow when no upload needed
        result = parameter_editor.should_upload_file_to_fc_workflow(
            selected_file, ask_confirmation, show_error, show_warning, get_progress_callback
        )

        # Assert: Workflow succeeds without any actions
        assert result is True
        ask_confirmation.assert_not_called()
        parameter_editor._flight_controller.upload_file_if_needed.assert_not_called()
        show_error.assert_not_called()
        show_warning.assert_not_called()

    def test_user_sees_error_when_upload_workflow_encounters_unexpected_exception(self, parameter_editor) -> None:
        """
        User sees appropriate error message when upload workflow encounters unexpected error (e.g., missing file).

        GIVEN: The upload workflow encounters an error during file operations (e.g., missing file)
        WHEN: The workflow handles the error
        THEN: An appropriate error message should be shown to the user and workflow should return False
        """
        # Arrange: Set up valid filenames but simulate missing file
        selected_file = "config.param"
        local_filename = "config.param"
        remote_filename = "config.param"

        parameter_editor._local_filesystem.get_upload_local_and_remote_filenames.return_value = (
            local_filename,
            remote_filename,
        )
        parameter_editor._local_filesystem.vehicle_configuration_file_exists.return_value = False

        ask_confirmation = MagicMock(return_value=True)
        show_error = MagicMock()
        show_warning = MagicMock()
        get_progress_callback = MagicMock(return_value=MagicMock())

        # Act: Execute workflow
        result = parameter_editor.should_upload_file_to_fc_workflow(
            selected_file,
            ask_confirmation=ask_confirmation,
            show_error=show_error,
            show_warning=show_warning,
            get_progress_callback=get_progress_callback,
        )

        # Assert: Workflow returns False and shows error with local filename
        assert result is False
        show_error.assert_called_once()

        # Verify error message matches actual code output
        error_call_args = show_error.call_args[0]
        assert "Local file config.param does not exist" in error_call_args[1]

        # Verify other callbacks were not called due to error
        ask_confirmation.assert_not_called()
        show_warning.assert_not_called()


class TestParameterUploadNewWorkflows:
    """Test newly refactored parameter upload workflows."""

    @pytest.mark.parametrize(("previous", "expected_changed"), [(5.0, 1), (7.0, 0), (None, 1)])
    def test_upload_counts_value_before_system_id_readback(self, parameter_editor, previous, expected_changed) -> None:
        """The readback can update the FC cache before the editor reports the change."""
        fc = parameter_editor._flight_controller
        fc.fc_parameters = {} if previous is None else {"SYSID_THISMAV": previous}

        def set_param(name: str, value: float) -> tuple[bool, str]:
            fc.fc_parameters[name] = value
            return True, ""

        fc.set_param.side_effect = set_param
        show_error = MagicMock()

        assert (
            parameter_editor._upload_parameters_to_fc({"SYSID_THISMAV": Par(7.0)}, show_error, update_tuning_report=False)
            == expected_changed
        )
        assert fc.fc_parameters["SYSID_THISMAV"] == 7.0
        show_error.assert_not_called()

    def test_user_can_upload_selected_parameters_successfully(self, parameter_editor) -> None:
        """
        User can upload selected parameters to flight controller.

        GIVEN: A user has selected parameters to upload
        WHEN: They upload the parameters
        THEN: Parameters should be uploaded and counts returned
        """
        # Arrange: Set up parameters to upload
        selected_params = {
            "PARAM1": Par(1.5),
            "PARAM2": Par(2.5),
        }
        parameter_editor._flight_controller.fc_parameters = {"PARAM1": 1.0, "PARAM2": 2.0}
        parameter_editor._local_filesystem.vehicle_dir = "."

        show_error = MagicMock()

        # Act: Upload parameters
        nr_changed = parameter_editor._upload_parameters_to_fc(selected_params, show_error)

        # Assert: Parameters uploaded successfully
        assert nr_changed == 2

        # Verify no errors were shown
        show_error.assert_not_called()

        # Verify set_param was called for each parameter
        assert parameter_editor._flight_controller.set_param.call_count == 2

    def test_user_handles_unchanged_parameters_during_upload(self, parameter_editor) -> None:
        """
        User handles parameters that don't change during upload.

        GIVEN: Parameters that are already at target values
        WHEN: User uploads these parameters
        THEN: They should be counted as unchanged (but method still returns only changed count)
        """
        # Arrange: Set up parameters that won't change
        selected_params = {
            "PARAM1": Par(1.0),  # Same as FC value
            "PARAM2": Par(2.0),  # Same as FC value
        }
        parameter_editor._flight_controller.fc_parameters = {"PARAM1": 1.0, "PARAM2": 2.0}
        parameter_editor._local_filesystem.vehicle_dir = "."
        show_error = MagicMock()

        # Mock is_within_tolerance to return True (values are the same)
        with patch("ardupilot_methodic_configurator.data_model_parameter_editor.is_within_tolerance", return_value=True):
            # Act: Upload parameters
            nr_changed = parameter_editor._upload_parameters_to_fc(selected_params, show_error)

        # Assert: No parameters changed
        assert nr_changed == 0
        show_error.assert_not_called()

    def test_user_handles_parameter_upload_errors(self, parameter_editor) -> None:
        """
        User handles errors during parameter upload.

        GIVEN: Parameters that fail to upload
        WHEN: User uploads these parameters
        THEN: Errors should be shown via callback and successful uploads counted
        """
        # Arrange: Set up parameters that will fail
        selected_params = {
            "PARAM1": Par(1.5),
            "PARAM2": Par(2.5),
        }

        # Mock set_param to raise ValueError for PARAM2
        def mock_set_param(param_name: str, _value: float) -> tuple[bool, str]:
            if param_name == "PARAM2":
                error_msg = "Invalid parameter value"
                raise ValueError(error_msg)
            return True, ""

        parameter_editor._flight_controller.set_param.side_effect = mock_set_param
        parameter_editor._flight_controller.fc_parameters = {"PARAM1": 1.0}
        parameter_editor._local_filesystem.vehicle_dir = "."
        show_error = MagicMock()

        # Act: Upload parameters
        nr_changed = parameter_editor._upload_parameters_to_fc(selected_params, show_error)

        # Assert: One success, one error
        assert nr_changed == 1

        # Verify error was shown via callback
        show_error.assert_called_once()
        error_call_args = show_error.call_args[0]
        assert "PARAM2" in error_call_args[1]
        assert "Invalid parameter value" in error_call_args[1]

    def test_user_handles_new_parameter_upload(self, parameter_editor) -> None:
        """
        User handles uploading new parameters not in FC.

        GIVEN: Parameters that don't exist in FC yet
        WHEN: User uploads these parameters
        THEN: They should be counted as changed
        """
        # Arrange: Set up new parameters
        selected_params = {
            "NEW_PARAM": Par(5.0),
        }
        parameter_editor._flight_controller.fc_parameters = {}  # No existing parameters
        parameter_editor._local_filesystem.vehicle_dir = "."
        show_error = MagicMock()

        # Act: Upload parameters
        nr_changed = parameter_editor._upload_parameters_to_fc(selected_params, show_error)

        # Assert: New parameter counted as changed
        assert nr_changed == 1
        show_error.assert_not_called()


# Tests for newly refactored business logic methods


class TestIMUTemperatureCalibrationMethods:
    """Test suite for IMU temperature calibration business logic methods."""

    @patch("ardupilot_methodic_configurator.data_model_parameter_editor.IMUfit")
    def test_handle_imu_temperature_calibration_workflow_success(self, mock_imufit, parameter_editor) -> None:
        """
        User successfully completes IMU calibration workflow with callbacks.

        GIVEN: A valid configuration step that requires IMU calibration
        WHEN: User completes the workflow with all confirmations
        THEN: Calibration should be performed successfully
        """
        # Arrange: Set up filesystem mocks
        parameter_editor._local_filesystem.tempcal_imu_result_param_tuple.return_value = (
            "25_imu_temperature_calibration.param",
            "/path/to/25_imu_temperature_calibration.param",
        )
        parameter_editor._local_filesystem.vehicle_dir = "/vehicle/dir"
        parameter_editor._local_filesystem.read_params_from_files.return_value = {"new": "params"}

        # Set up mock callbacks
        ask_confirmation_mock = MagicMock(return_value=True)
        select_file_mock = MagicMock(return_value="/path/to/logfile.bin")
        show_warning_mock = MagicMock()
        show_error_mock = MagicMock()
        progress_callback_mock = MagicMock()
        get_progress_callback_mock = MagicMock(return_value=progress_callback_mock)
        mock_imufit.return_value = CalibrationResult()

        # Act: Run the workflow
        result = parameter_editor.handle_imu_temperature_calibration_workflow(
            "25_imu_temperature_calibration.param",
            ask_user_confirmation=ask_confirmation_mock,
            select_file=select_file_mock,
            show_warning=show_warning_mock,
            show_error=show_error_mock,
            get_progress_callback=get_progress_callback_mock,
        )

        # Assert: Workflow should succeed
        assert result is True
        ask_confirmation_mock.assert_called_once()
        select_file_mock.assert_called_once_with("Select ArduPilot binary log file", ["*.bin", "*.BIN"])
        show_warning_mock.assert_called_once()
        show_error_mock.assert_not_called()
        mock_imufit.assert_called_once_with(
            logfile="/path/to/logfile.bin",
            outfile="/path/to/25_imu_temperature_calibration.param",
            figpath="/vehicle/dir",
            progress_callback=progress_callback_mock,
            show_figures=None,
        )
        parameter_editor._local_filesystem.read_params_from_files.assert_called_once()

    def test_handle_imu_temperature_calibration_workflow_user_declines_confirmation(self, parameter_editor) -> None:
        """
        User declines IMU calibration confirmation.

        GIVEN: A valid configuration step that requires IMU calibration
        WHEN: User declines the confirmation dialog
        THEN: Workflow should exit early without performing calibration
        """
        # Arrange: Set up filesystem mock
        parameter_editor._local_filesystem.tempcal_imu_result_param_tuple.return_value = (
            "25_imu_temperature_calibration.param",
            "/path/to/25_imu_temperature_calibration.param",
        )

        # Set up mock callbacks with user declining
        ask_confirmation_mock = MagicMock(return_value=False)
        select_file_mock = MagicMock()
        show_warning_mock = MagicMock()
        show_error_mock = MagicMock()

        # Act: Run the workflow
        result = parameter_editor.handle_imu_temperature_calibration_workflow(
            "25_imu_temperature_calibration.param",
            ask_user_confirmation=ask_confirmation_mock,
            select_file=select_file_mock,
            show_warning=show_warning_mock,
            show_error=show_error_mock,
        )

        # Assert: Workflow should exit early
        assert result is False
        ask_confirmation_mock.assert_called_once()
        select_file_mock.assert_not_called()
        show_warning_mock.assert_not_called()
        show_error_mock.assert_not_called()

    def test_handle_imu_temperature_calibration_workflow_user_cancels_file_selection(self, parameter_editor) -> None:
        """
        User cancels file selection dialog.

        GIVEN: A valid configuration step that requires IMU calibration
        WHEN: User confirms but cancels file selection
        THEN: Workflow should exit without performing calibration
        """
        # Arrange: Set up filesystem mock
        parameter_editor._local_filesystem.tempcal_imu_result_param_tuple.return_value = (
            "25_imu_temperature_calibration.param",
            "/path/to/25_imu_temperature_calibration.param",
        )

        # Set up mock callbacks with file selection cancelled
        ask_confirmation_mock = MagicMock(return_value=True)
        select_file_mock = MagicMock(return_value=None)  # User cancelled
        show_warning_mock = MagicMock()
        show_error_mock = MagicMock()

        # Act: Run the workflow
        result = parameter_editor.handle_imu_temperature_calibration_workflow(
            "25_imu_temperature_calibration.param",
            ask_user_confirmation=ask_confirmation_mock,
            select_file=select_file_mock,
            show_warning=show_warning_mock,
            show_error=show_error_mock,
        )

        # Assert: Workflow should exit without calibration
        assert result is False
        ask_confirmation_mock.assert_called_once()
        select_file_mock.assert_called_once()
        show_warning_mock.assert_not_called()
        show_error_mock.assert_not_called()

    @patch("ardupilot_methodic_configurator.data_model_parameter_editor.IMUfit")
    def test_handle_imu_temperature_calibration_workflow_calibration_fails(self, mock_imufit, parameter_editor) -> None:
        """
        User completes workflow but calibration fails.

        GIVEN: A valid configuration step that requires IMU calibration
        WHEN: User completes workflow but calibration fails
        THEN: Error callback should be called and workflow should return False
        """
        # Arrange: Set up filesystem mocks for failure scenario
        parameter_editor._local_filesystem.tempcal_imu_result_param_tuple.return_value = (
            "25_imu_temperature_calibration.param",
            "/path/to/25_imu_temperature_calibration.param",
        )
        parameter_editor._local_filesystem.vehicle_dir = "/vehicle/dir"
        mock_imufit.side_effect = CalibrationError("The log file has no usable IMU data")

        # Set up mock callbacks
        ask_confirmation_mock = MagicMock(return_value=True)
        select_file_mock = MagicMock(return_value="/path/to/logfile.bin")
        show_warning_mock = MagicMock()
        show_error_mock = MagicMock()

        # Act: Run the workflow
        result = parameter_editor.handle_imu_temperature_calibration_workflow(
            "25_imu_temperature_calibration.param",
            ask_user_confirmation=ask_confirmation_mock,
            select_file=select_file_mock,
            show_warning=show_warning_mock,
            show_error=show_error_mock,
        )

        assert result is False
        ask_confirmation_mock.assert_called_once()
        select_file_mock.assert_called_once()
        show_error_mock.assert_called_once()
        assert "no usable IMU data" in show_error_mock.call_args.args[1]
        show_warning_mock.assert_called_once()
        mock_imufit.assert_called_once()

    def test_parameters_are_reloaded_when_the_calibration_fails(self, parameter_editor) -> None:
        """
        The editor never keeps values that differ from the files.

        GIVEN: A calibration that fails after it may have written the results file
        WHEN: The user runs it
        THEN: The parameter files are read again
        AND: The workflow reports the failure
        """
        filesystem = parameter_editor._local_filesystem
        filesystem.tempcal_imu_result_param_tuple.return_value = ("03_imu.param", "/vehicle/03_imu.param")
        show_error = MagicMock()

        with patch(
            "ardupilot_methodic_configurator.data_model_parameter_editor.IMUfit",
            side_effect=CalibrationError("A file of the calibration could not be used"),
        ):
            result = parameter_editor.handle_imu_temperature_calibration_workflow(
                "03_imu.param",
                ask_user_confirmation=MagicMock(return_value=True),
                select_file=MagicMock(return_value="flight.bin"),
                show_warning=MagicMock(),
                show_error=show_error,
            )

        assert result is False
        show_error.assert_called_once()
        filesystem.read_params_from_files.assert_called_once_with()

    def test_warnings_of_a_finished_calibration_are_shown_to_the_user(self, parameter_editor) -> None:
        """
        A calibration that finished with a problem in the graphs is a success that tells the user.

        GIVEN: A calibration that wrote the results and reports a warning about the graphs
        WHEN: The user runs it
        THEN: The workflow reports success
        AND: The warning is shown after the one that asks the user to wait
        AND: No error is shown
        """
        parameter_editor._local_filesystem.tempcal_imu_result_param_tuple.return_value = (
            "03_imu.param",
            "/vehicle/03_imu.param",
        )
        show_warning, show_error = MagicMock(), MagicMock()

        with patch(
            "ardupilot_methodic_configurator.data_model_parameter_editor.IMUfit",
            return_value=CalibrationResult(warnings=("The graphs could not be shown",)),
        ):
            result = parameter_editor.handle_imu_temperature_calibration_workflow(
                "03_imu.param",
                ask_user_confirmation=MagicMock(return_value=True),
                select_file=MagicMock(return_value="flight.bin"),
                show_warning=show_warning,
                show_error=show_error,
            )

        assert result is True
        assert [call.args[1] for call in show_warning.call_args_list][-1] == "The graphs could not be shown"
        assert show_warning.call_count == 2
        show_error.assert_not_called()

    def test_parameters_are_reloaded_even_when_the_failure_is_not_expected(self, parameter_editor) -> None:
        """
        The editor never keeps values that differ from the files, whatever fails.

        GIVEN: A calibration that fails with an error nobody expected, after it may have written the results file
        WHEN: The user runs it
        THEN: The parameter files are read again
        AND: The error is not hidden
        """
        filesystem = parameter_editor._local_filesystem
        filesystem.tempcal_imu_result_param_tuple.return_value = ("03_imu.param", "/vehicle/03_imu.param")

        with (
            patch(
                "ardupilot_methodic_configurator.data_model_parameter_editor.IMUfit", side_effect=RuntimeError("window failed")
            ),
            pytest.raises(RuntimeError, match="window failed"),
        ):
            parameter_editor.handle_imu_temperature_calibration_workflow(
                "03_imu.param",
                ask_user_confirmation=MagicMock(return_value=True),
                select_file=MagicMock(return_value="flight.bin"),
                show_warning=MagicMock(),
                show_error=MagicMock(),
            )

        filesystem.read_params_from_files.assert_called_once_with()

    def test_handle_imu_temperature_calibration_workflow_with_non_matching_file(self, parameter_editor) -> None:
        """
        User attempts workflow with non-matching file.

        GIVEN: A configuration step that doesn't require IMU calibration
        WHEN: User attempts IMU calibration workflow
        THEN: Workflow should exit early without any user interaction
        """
        # Arrange: Set up filesystem mock for non-matching file
        parameter_editor._local_filesystem.tempcal_imu_result_param_tuple.return_value = (
            "25_imu_temperature_calibration.param",
            "/path/to/25_imu_temperature_calibration.param",
        )

        # Set up mock callbacks (should not be called)
        ask_confirmation_mock = MagicMock()
        select_file_mock = MagicMock()
        show_warning_mock = MagicMock()
        show_error_mock = MagicMock()

        # Act: Run the workflow with non-matching file
        result = parameter_editor.handle_imu_temperature_calibration_workflow(
            "other_file.param",
            ask_user_confirmation=ask_confirmation_mock,
            select_file=select_file_mock,
            show_warning=show_warning_mock,
            show_error=show_error_mock,
        )

        # Assert: Workflow should exit early without user interaction
        assert result is False
        ask_confirmation_mock.assert_not_called()
        select_file_mock.assert_not_called()
        show_warning_mock.assert_not_called()
        show_error_mock.assert_not_called()


class TestParameterSummaryMethods:
    """Test suite for parameter summary generation business logic methods."""

    def test_generate_parameter_summary_with_valid_parameters(self, parameter_editor) -> None:
        """
        User generates parameter summary with valid FC parameters.

        GIVEN: Flight controller with valid parameters
        WHEN: User generates parameter summary
        THEN: Summary should contain all categorized parameter groups
        """
        # Arrange: Set up FC with parameters
        parameter_editor._flight_controller.fc_parameters = {
            "PARAM1": 1.0,
            "PARAM2": 2.0,
            "PARAM3": 3.0,
        }

        # Mock the filesystem methods
        annotated_params = {"PARAM1": Par(1.0), "PARAM2": Par(2.0), "PARAM3": Par(3.0)}
        parameter_editor._local_filesystem.annotate_intermediate_comments_to_param_dict.return_value = annotated_params

        read_only = {"PARAM1": Par(1.0)}
        calibrations = {"PARAM2": Par(2.0)}
        ids = {}
        non_calibrations_non_ids = {"PARAM3": Par(3.0)}
        parameter_editor._local_filesystem.categorize_parameters.return_value = (
            read_only,
            calibrations,
            ids,
            non_calibrations_non_ids,
        )

        # Act: Generate parameter summary
        result = parameter_editor._generate_parameter_summary()

        # Assert: Summary should contain all categories
        assert isinstance(result, dict)
        assert "complete" in result
        assert "read_only" in result
        assert "calibrations" in result
        assert "ids" in result
        assert "non_calibrations_non_ids" in result
        assert result["complete"] == annotated_params
        assert result["read_only"] == read_only
        assert result["calibrations"] == calibrations
        assert result["ids"] == ids
        assert result["non_calibrations_non_ids"] == non_calibrations_non_ids

    def test_generate_parameter_summary_with_no_fc_parameters(self, parameter_editor) -> None:
        """
        User generates parameter summary with no FC parameters.

        GIVEN: Flight controller with no parameters
        WHEN: User generates parameter summary
        THEN: Summary should return empty dictionary
        """
        # Arrange: Set up FC with no parameters
        parameter_editor._flight_controller.fc_parameters = None

        # Act: Generate parameter summary
        result = parameter_editor._generate_parameter_summary()

        # Assert: Should return empty dictionary or None
        assert result == {} or result is None

    def test_generate_parameter_summary_with_empty_fc_parameters(self, parameter_editor) -> None:
        """
        User generates parameter summary with empty FC parameters.

        GIVEN: Flight controller with empty parameters dictionary
        WHEN: User generates parameter summary
        THEN: Summary should return empty dictionary
        """
        # Arrange: Set up FC with empty parameters
        parameter_editor._flight_controller.fc_parameters = {}

        # Act: Generate parameter summary
        result = parameter_editor._generate_parameter_summary()

        # Assert: Should return empty dictionary or None
        assert result == {} or result is None

    def test_get_parameter_summary_msg_with_valid_summary(self, parameter_editor) -> None:
        """
        User gets parameter summary message with valid data.

        GIVEN: Valid parameter summary from generate_parameter_summary
        WHEN: User gets parameter summary message
        THEN: Message should contain formatted summary text with correct counts
        """
        # Arrange: Set up FC with parameters for summary generation
        parameter_editor._flight_controller.fc_parameters = {
            "PARAM1": 1.0,
            "PARAM2": 2.0,
            "PARAM3": 3.0,
            "PARAM4": 4.0,
        }

        # Mock the filesystem methods with realistic data
        annotated_params = {
            "PARAM1": Par(1.0),
            "PARAM2": Par(2.0),
            "PARAM3": Par(3.0),
            "PARAM4": Par(4.0),
        }
        parameter_editor._local_filesystem.annotate_intermediate_comments_to_param_dict.return_value = annotated_params

        read_only = ParDict({"PARAM1": Par(1.0)})
        calibrations = ParDict({"PARAM2": Par(2.0), "PARAM3": Par(3.0)})
        ids = ParDict()
        non_calibrations_non_ids = ParDict({"PARAM4": Par(4.0)})
        parameter_editor._local_filesystem.categorize_parameters.return_value = (
            read_only,
            calibrations,
            ids,
            non_calibrations_non_ids,
        )

        # Act: Get parameter summary message
        summary = parameter_editor._generate_parameter_summary()
        result = parameter_editor._get_parameter_summary_msg(summary)

        # Assert: Message should contain formatted summary text
        assert isinstance(result, str)
        assert "Methodic configuration of 4 parameters complete" in result
        assert "1 non-default read-only parameters" in result
        assert "2 non-default writable sensor-calibrations" in result
        assert "0 non-default ID parameters" in result
        assert "1 non-default writable non-sensor-calibrations non-IDs" in result
        assert "0 kept their default value" in result

    def test_get_parameter_summary_msg_with_empty_summary(self, parameter_editor) -> None:
        """
        User gets parameter summary message with empty data.

        GIVEN: No FC parameters available
        WHEN: User gets parameter summary message
        THEN: Message should indicate no parameters available
        """
        # Arrange: Set up FC with no parameters
        parameter_editor._flight_controller.fc_parameters = None

        # Act: Get parameter summary message
        summary = parameter_editor._generate_parameter_summary()
        result = parameter_editor._get_parameter_summary_msg(summary)

        # Assert: Should return appropriate message
        assert isinstance(result, str)
        assert "No parameters available for summary" in result


class TestFileNavigationMethods:
    """Test suite for file navigation business logic methods."""

    def test_get_next_non_optional_file_with_valid_sequence(self, parameter_editor) -> None:
        """
        User navigates to next non-optional file in valid sequence.

        GIVEN: File parameters with sequential files including optional ones
        WHEN: User gets next non-optional file
        THEN: Method should skip optional files and return next mandatory file
        """
        # Arrange: Set up file parameters with mixed optional/mandatory files
        parameter_editor._local_filesystem.file_parameters = {
            "01_first.param": {"PARAM1": Par(1.0)},
            "02_optional.param": {"PARAM2": Par(2.0)},
            "03_mandatory.param": {"PARAM3": Par(3.0)},
            "04_final.param": {"PARAM4": Par(4.0)},
        }

        # Mock optional checking - 02_optional.param is optional, others are mandatory
        mock_is_optional = MagicMock(side_effect=lambda filename, **_kwargs: filename == "02_optional.param")
        parameter_editor.is_configuration_step_optional = mock_is_optional

        # Act: Get next non-optional file from first file
        result = parameter_editor.get_next_non_optional_file("01_first.param")

        # Assert: Should skip optional file and return next mandatory
        assert result == "03_mandatory.param"

    def test_get_next_non_optional_file_with_current_file_not_found(self, parameter_editor) -> None:
        """
        User navigates from file not in the list.

        GIVEN: Current file that doesn't exist in file parameters
        WHEN: User gets next non-optional file
        THEN: Method should return None
        """
        # Arrange: Set up file parameters without the current file
        parameter_editor._local_filesystem.file_parameters = {
            "01_first.param": {"PARAM1": Par(1.0)},
            "02_second.param": {"PARAM2": Par(2.0)},
        }

        # Act: Get next non-optional file from non-existent file
        result = parameter_editor.get_next_non_optional_file("nonexistent.param")

        # Assert: Should return None
        assert result is None

    def test_get_next_non_optional_file_at_end_of_sequence(self, parameter_editor) -> None:
        """
        User navigates from last file in sequence.

        GIVEN: Current file is the last file in parameters
        WHEN: User gets next non-optional file
        THEN: Method should return None indicating end of sequence
        """
        # Arrange: Set up file parameters with current file as last
        parameter_editor._local_filesystem.file_parameters = {
            "01_first.param": {"PARAM1": Par(1.0)},
            "02_second.param": {"PARAM2": Par(2.0)},
            "03_last.param": {"PARAM3": Par(3.0)},
        }

        # Mock optional checking - all files are mandatory
        parameter_editor.is_configuration_step_optional = MagicMock(return_value=False)

        # Act: Get next non-optional file from last file
        result = parameter_editor.get_next_non_optional_file("03_last.param")

        # Assert: Should return None at end of sequence
        assert result is None

    def test_get_next_non_optional_file_with_all_remaining_optional(self, parameter_editor) -> None:
        """
        User navigates when all remaining files are optional.

        GIVEN: Current file with all subsequent files being optional
        WHEN: User gets next non-optional file
        THEN: Method should return None as no mandatory files remain
        """
        # Arrange: Set up file parameters with remaining files all optional
        parameter_editor._local_filesystem.file_parameters = {
            "01_first.param": {"PARAM1": Par(1.0)},
            "02_optional1.param": {"PARAM2": Par(2.0)},
            "03_optional2.param": {"PARAM3": Par(3.0)},
            "04_optional3.param": {"PARAM4": Par(4.0)},
        }

        # Mock optional checking - all files after first are optional
        mock_is_optional = MagicMock(side_effect=lambda filename, **_kwargs: filename != "01_first.param")
        parameter_editor.is_configuration_step_optional = mock_is_optional

        # Act: Get next non-optional file from first file
        result = parameter_editor.get_next_non_optional_file("01_first.param")

        # Assert: Should return None as all remaining files are optional
        assert result is None

    def test_get_next_non_optional_file_with_empty_file_parameters(self, parameter_editor) -> None:
        """
        User navigates with no file parameters available.

        GIVEN: Empty file parameters dictionary
        WHEN: User gets next non-optional file
        THEN: Method should return None
        """
        # Arrange: Set up empty file parameters
        parameter_editor._local_filesystem.file_parameters = {}

        # Act: Get next non-optional file
        result = parameter_editor.get_next_non_optional_file("any_file.param")

        # Assert: Should return None
        assert result is None

    def test_get_previous_non_optional_file_skips_optional_steps_in_simple_mode(self, parameter_editor) -> None:
        """
        User returns to the preceding required step in simple mode.

        GIVEN: An optional step between the current and preceding required steps
        WHEN: The user requests the preceding configuration step
        THEN: The optional step is skipped
        """
        # Arrange (Given): Create a sequence containing an optional intermediate step.
        parameter_editor._local_filesystem.file_parameters = {
            "01_required.param": {"PARAM1": Par(1.0)},
            "02_optional.param": {"PARAM2": Par(2.0)},
            "03_current.param": {"PARAM3": Par(3.0)},
        }
        parameter_editor.is_configuration_step_optional = MagicMock(
            side_effect=lambda filename, threshold_pct=20: filename == "02_optional.param" and threshold_pct >= 0
        )

        # Act (When): Find the preceding step for the current configuration file.
        result = parameter_editor.get_previous_non_optional_file("03_current.param")

        # Assert (Then): The preceding required step is selected.
        assert result == "01_required.param"

    def test_get_previous_non_optional_file_at_beginning(self, parameter_editor) -> None:
        """
        User cannot navigate before the first configuration step.

        GIVEN: The first configuration step is active
        WHEN: The user requests the preceding step
        THEN: No previous step is available
        """
        # Arrange (Given): Create a configuration sequence with the first step selected.
        parameter_editor._local_filesystem.file_parameters = {
            "01_first.param": {"PARAM1": Par(1.0)},
            "02_second.param": {"PARAM2": Par(2.0)},
        }

        # Act (When): Find the preceding step from the first file.
        result = parameter_editor.get_previous_non_optional_file("01_first.param")

        # Assert (Then): There is no step before the first one.
        assert result is None

    def test_user_can_navigate_to_optional_steps_in_advanced_mode(self, parameter_editor) -> None:
        """
        User can navigate in either direction through optional steps in advanced mode.

        GIVEN: An optional step sits between two required configuration steps
        WHEN: The user navigates forward or backward in advanced mode
        THEN: The adjacent optional step is available in both directions
        """
        # Arrange (Given): Create a sequence containing an optional intermediate step.
        parameter_editor._local_filesystem.file_parameters = {
            "01_first.param": {"PARAM1": Par(1.0)},
            "02_optional.param": {"PARAM2": Par(2.0)},
            "03_last.param": {"PARAM3": Par(3.0)},
        }
        parameter_editor.is_configuration_step_optional = MagicMock(
            side_effect=lambda filename, threshold_pct=20: filename == "02_optional.param" and threshold_pct >= 0
        )

        # Act (When): Navigate from each required endpoint in advanced mode.
        next_file = parameter_editor.get_next_non_optional_file("01_first.param", gui_complexity="advanced")
        previous_file = parameter_editor.get_previous_non_optional_file("03_last.param", gui_complexity="advanced")

        # Assert (Then): Advanced mode exposes the optional adjacent step in either direction.
        assert next_file == "02_optional.param"
        assert previous_file == "02_optional.param"


class TestResetAndReconnectWorkflow:
    """Test class for reset and reconnect workflow methods."""

    def test_user_can_complete_reset_workflow_when_reset_required(self, parameter_editor) -> None:
        """
        User can complete reset workflow when reset is definitively required.

        GIVEN: A user has parameters that require flight controller reset
        WHEN: They execute the reset workflow with required reset flag
        THEN: Reset should be performed without asking for confirmation
        """
        # Arrange: Set up mock callbacks
        ask_confirmation_mock = MagicMock()
        show_error_mock = MagicMock()
        progress_callback_mock = MagicMock()

        # Mock successful reset
        with patch.object(parameter_editor, "_reset_and_reconnect_flight_controller", return_value=None):
            # Act: Execute workflow with required reset
            result = parameter_editor.reset_and_reconnect_workflow(
                fc_reset_required=True,
                fc_reset_unsure=[],
                ask_confirmation=ask_confirmation_mock,
                show_error=show_error_mock,
                progress_callback=progress_callback_mock,
            )

        # Assert: Workflow completed successfully
        assert result is True

        # Verify confirmation was not asked since reset was required
        ask_confirmation_mock.assert_not_called()

        # Verify no errors were shown
        show_error_mock.assert_not_called()

    def test_user_confirms_reset_for_uncertain_parameters(self, parameter_editor) -> None:
        """
        User confirms reset when parameters potentially require reset.

        GIVEN: A user has parameters that potentially require reset
        WHEN: They confirm the reset action
        THEN: Reset should be performed successfully
        """
        # Arrange: Set up mock callbacks
        ask_confirmation_mock = MagicMock(return_value=True)  # User confirms
        show_error_mock = MagicMock()
        progress_callback_mock = MagicMock()

        # Mock successful reset
        with patch.object(parameter_editor, "_reset_and_reconnect_flight_controller", return_value=None):
            # Act: Execute workflow with uncertain parameters
            result = parameter_editor.reset_and_reconnect_workflow(
                fc_reset_required=False,
                fc_reset_unsure=["PARAM1", "PARAM2"],
                ask_confirmation=ask_confirmation_mock,
                show_error=show_error_mock,
                progress_callback=progress_callback_mock,
            )

        # Assert: Workflow completed successfully
        assert result is True

        # Verify confirmation was asked with proper message
        ask_confirmation_mock.assert_called_once()
        call_args = ask_confirmation_mock.call_args
        assert call_args[0][0] == "Possible reset required"
        assert "PARAM1, PARAM2" in call_args[0][1]
        assert "potentially require a reset" in call_args[0][1]

        # Verify no errors were shown
        show_error_mock.assert_not_called()

    def test_user_declines_reset_for_uncertain_parameters(self, parameter_editor) -> None:
        """
        User declines reset when parameters potentially require reset.

        GIVEN: A user has parameters that potentially require reset
        WHEN: They decline the reset action
        THEN: Reset should not be performed but workflow should succeed
        """
        # Arrange: Set up mock callbacks
        ask_confirmation_mock = MagicMock(return_value=False)  # User declines
        show_error_mock = MagicMock()
        progress_callback_mock = MagicMock()

        # Act: Execute workflow with uncertain parameters
        result = parameter_editor.reset_and_reconnect_workflow(
            fc_reset_required=False,
            fc_reset_unsure=["PARAM1"],
            ask_confirmation=ask_confirmation_mock,
            show_error=show_error_mock,
            progress_callback=progress_callback_mock,
        )

        # Assert: Workflow completed without reset
        assert result is True

        # Verify confirmation was asked
        ask_confirmation_mock.assert_called_once()

        # Verify no errors were shown
        show_error_mock.assert_not_called()

    def test_user_handles_reset_failure_with_error_message(self, parameter_editor) -> None:
        """
        User handles reset failure when error message is returned.

        GIVEN: A user initiates reset but flight controller returns error
        WHEN: Reset fails with error message
        THEN: Error should be shown and workflow should return False
        """
        # Arrange: Set up mock callbacks
        ask_confirmation_mock = MagicMock()
        show_error_mock = MagicMock()
        progress_callback_mock = MagicMock()

        # Mock failed reset with error message
        error_message = "Connection timeout during reset"
        with patch.object(parameter_editor, "_reset_and_reconnect_flight_controller", return_value=error_message):
            # Act: Execute workflow with required reset
            result = parameter_editor.reset_and_reconnect_workflow(
                fc_reset_required=True,
                fc_reset_unsure=[],
                ask_confirmation=ask_confirmation_mock,
                show_error=show_error_mock,
                progress_callback=progress_callback_mock,
            )

        # Assert: Workflow failed
        assert result is False

        # Verify error was shown to user
        show_error_mock.assert_called_once_with("ArduPilot methodic configurator", error_message)

    def test_user_handles_reset_exception(self, parameter_editor) -> None:
        """
        User handles reset exception during flight controller reset.

        GIVEN: A user initiates reset but exception occurs
        WHEN: Reset raises exception
        THEN: Exception should be caught, error shown, and workflow should return False
        """
        # Arrange: Set up mock callbacks
        ask_confirmation_mock = MagicMock()
        show_error_mock = MagicMock()
        progress_callback_mock = MagicMock()

        # Mock reset returning error message
        error_message = "Failed to reset flight controller: Communication error"
        with patch.object(parameter_editor, "_reset_and_reconnect_flight_controller", return_value=error_message):
            # Act: Execute workflow with required reset
            result = parameter_editor.reset_and_reconnect_workflow(
                fc_reset_required=True,
                fc_reset_unsure=[],
                ask_confirmation=ask_confirmation_mock,
                show_error=show_error_mock,
                progress_callback=progress_callback_mock,
            )

        # Assert: Workflow failed
        assert result is False

        # Verify error was shown to user with error message
        show_error_mock.assert_called_once_with("ArduPilot methodic configurator", error_message)

    def test_no_reset_needed_when_no_requirements(self, parameter_editor) -> None:
        """
        No reset performed when neither required nor uncertain parameters exist.

        GIVEN: A user has no reset requirements
        WHEN: They execute the reset workflow
        THEN: No reset should be performed and workflow should succeed
        """
        # Arrange: Set up mock callbacks
        ask_confirmation_mock = MagicMock()
        show_error_mock = MagicMock()
        progress_callback_mock = MagicMock()

        # Act: Execute workflow with no reset requirements
        result = parameter_editor.reset_and_reconnect_workflow(
            fc_reset_required=False,
            fc_reset_unsure=[],
            ask_confirmation=ask_confirmation_mock,
            show_error=show_error_mock,
            progress_callback=progress_callback_mock,
        )

        # Assert: Workflow completed without reset
        assert result is True

        # Verify no user interaction occurred
        ask_confirmation_mock.assert_not_called()
        show_error_mock.assert_not_called()


class TestParameterEditorFrontendAPI:
    """Test the frontend API methods that were refactored from parameter editor."""

    def test_user_can_access_vehicle_directory_path(self, parameter_editor) -> None:
        """
        User can access the vehicle directory path through the parameter editor.

        GIVEN: A parameter editor with a filesystem
        WHEN: The user requests the vehicle directory
        THEN: The correct directory path is returned
        """
        # Arrange: Set up expected directory path
        expected_path = "/test/vehicle/dir"
        parameter_editor._local_filesystem.vehicle_dir = expected_path

        # Act: Get vehicle directory
        result = parameter_editor.get_vehicle_directory()

        # Assert: Correct path returned
        assert result == expected_path

    def test_user_can_get_list_of_available_parameter_files(self, parameter_editor) -> None:
        """
        User can get a list of all available parameter files.

        GIVEN: A parameter editor with parameter files loaded
        WHEN: The user requests the list of parameter files
        THEN: A list of all parameter file names is returned
        """
        # Arrange: Set up parameter files in filesystem
        expected_files = ["01_first.param", "02_second.param", "complete.param"]
        parameter_editor._local_filesystem.file_parameters = {file: {} for file in expected_files}

        # Act: Get parameter files
        result = parameter_editor.parameter_files()

        # Assert: All files returned
        assert result == expected_files

    def test_user_can_check_if_parameter_documentation_is_available(self, parameter_editor) -> None:
        """
        User can check if parameter documentation is available.

        GIVEN: A parameter editor with documentation loaded
        WHEN: The user checks if documentation is available
        THEN: True is returned when documentation exists, False when it doesn't
        """
        # Test with documentation available
        parameter_editor._local_filesystem.doc_dict = {"PARAM1": {"description": "Test param"}}
        assert parameter_editor.parameter_documentation_available() is True

        # Test without documentation
        parameter_editor._local_filesystem.doc_dict = {}
        assert parameter_editor.parameter_documentation_available() is False

        # Test with None documentation
        parameter_editor._local_filesystem.doc_dict = None
        assert parameter_editor.parameter_documentation_available() is False

    def test_user_can_access_configuration_phases(self, parameter_editor) -> None:
        """
        User can access the configuration phases information.

        GIVEN: A parameter editor with configuration phases
        WHEN: The user requests configuration phases
        THEN: The phases dictionary is returned
        """
        # Arrange: Set up configuration phases
        expected_phases = {"phase1": {"start": 1, "end": 10, "weight": 1.0}, "phase2": {"start": 11, "end": 20, "weight": 2.0}}
        parameter_editor._local_filesystem.configuration_phases = expected_phases

        # Act: Get configuration phases
        result = parameter_editor.configuration_phases()

        # Assert: Correct phases returned
        assert result == expected_phases

    def test_user_can_write_current_file_marker(self, parameter_editor) -> None:
        """
        User can write a marker indicating the current file being processed.

        GIVEN: A parameter editor with a current file set
        WHEN: The user writes the current file marker
        THEN: The filesystem is instructed to write the last uploaded filename
        """
        # Arrange: Set current file
        parameter_editor.current_file = "05_current.param"

        # Act: Write current file marker
        parameter_editor._write_current_file()

        # Assert: Filesystem method called with correct file
        parameter_editor._local_filesystem.write_last_uploaded_filename.assert_called_once_with("05_current.param")

    def test_user_can_export_current_parameter_file(self, parameter_editor) -> None:
        """
        User can export the current parameter file with or without documentation.

        GIVEN: A parameter editor with current file parameters
        WHEN: The user exports the current file
        THEN: The filesystem exports the parameters with the specified documentation setting
        """
        # Arrange: Set up current file and parameters
        parameter_editor.current_file = "test_file.param"
        test_params = {"PARAM1": Par(1.0, ""), "PARAM2": Par(2.0, "")}
        parameter_editor._local_filesystem.file_parameters = {"test_file.param": test_params}

        # Populate domain model (simulating what _repopulate_configuration_step_parameters does)
        parameter_editor.current_step_parameters = {
            "PARAM1": ArduPilotParameter("PARAM1", test_params["PARAM1"], {}, {}),
            "PARAM2": ArduPilotParameter("PARAM2", test_params["PARAM2"], {}, {}),
        }

        # Act: Export current file with documentation
        parameter_editor._export_current_file(annotate_doc=True)

        # Assert: Filesystem export called correctly with right filename and annotate flag
        parameter_editor._local_filesystem.export_to_param.assert_called_once()  # type: ignore[call-arg]
        call_args = parameter_editor._local_filesystem.export_to_param.call_args  # type: ignore[attr-defined]
        exported_params, filename, annotate = call_args[0]

        assert filename == "test_file.param"
        assert annotate is True
        # Check that exported parameters have the same keys and values as original
        assert set(exported_params.keys()) == set(test_params.keys())
        for key, value in test_params.items():
            assert exported_params[key] == value

    def test_user_can_get_documentation_text_and_url_for_current_file(self, parameter_editor) -> None:
        """
        User can get documentation text and URL for the current file.

        GIVEN: A parameter editor with current file set
        WHEN: The user requests documentation for a specific type
        THEN: The documentation text and URL are returned from the filesystem
        """
        # Arrange: Set current file and mock filesystem response
        parameter_editor.current_file = "current_file.param"
        parameter_editor._local_filesystem.get_documentation_text_and_url.side_effect = None
        parameter_editor._local_filesystem.get_documentation_text_and_url.return_value = (
            "Test documentation",
            "http://example.com/docs",
        )

        # Act: Get documentation
        result = parameter_editor.get_documentation_text_and_url("blog")

        # Assert: Correct documentation returned and filesystem called with current file
        assert result == ("Test documentation", "http://example.com/docs")
        parameter_editor._local_filesystem.get_documentation_text_and_url.assert_called_once_with("current_file.param", "blog")

    def test_user_gets_empty_list_when_no_parameter_files_exist(self, parameter_editor) -> None:
        """
        User gets an empty list when no parameter files exist.

        GIVEN: A parameter editor with no parameter files
        WHEN: The user requests the list of parameter files
        THEN: An empty list is returned
        """
        # Arrange: No parameter files
        parameter_editor._local_filesystem.file_parameters = {}

        # Act: Get parameter files
        result = parameter_editor.parameter_files()

        # Assert: Empty list returned
        assert result == []

    def test_user_can_export_current_file_without_documentation(self, parameter_editor) -> None:
        """
        User can export the current parameter file without documentation annotations.

        GIVEN: A parameter editor with current file parameters
        WHEN: The user exports the current file without documentation
        THEN: The filesystem exports the parameters without documentation
        """
        # Arrange: Set up current file and parameters
        parameter_editor.current_file = "test_file.param"
        test_params = {"PARAM1": Par(1.0, "")}
        parameter_editor._local_filesystem.file_parameters = {"test_file.param": test_params}

        # Populate domain model (simulating what _repopulate_configuration_step_parameters does)
        parameter_editor.current_step_parameters = {
            "PARAM1": ArduPilotParameter("PARAM1", test_params["PARAM1"], {}, {}),
        }

        # Act: Export current file without documentation
        parameter_editor._export_current_file(annotate_doc=False)

        # Assert: Filesystem export called correctly with right filename and annotate flag
        parameter_editor._local_filesystem.export_to_param.assert_called_once()  # type: ignore[call-arg]
        call_args = parameter_editor._local_filesystem.export_to_param.call_args  # type: ignore[attr-defined]
        exported_params, filename, annotate = call_args[0]

        assert filename == "test_file.param"
        assert annotate is False
        # Check that exported parameters have the same keys and values as original
        assert set(exported_params.keys()) == set(test_params.keys())
        for key, value in test_params.items():
            assert exported_params[key] == value


class TestParameterValueUpdatePresenter:
    """Verify the presenter-style results returned by update_parameter_value."""

    def test_missing_parameter_returns_error(self, parameter_editor) -> None:
        result = parameter_editor.update_parameter_value("MISSING", "1.0")

        assert result.status is ParameterValueUpdateStatus.ERROR
        assert result.title == "Parameter not found"
        assert "MISSING" in (result.message or "")

    def test_successful_update_returns_updated_status(self, parameter_editor) -> None:
        parameter_editor.current_step_parameters = {"ANGLE_MAX": ArduPilotParameter("ANGLE_MAX", Par(10.0, "comment"))}

        result = parameter_editor.update_parameter_value("ANGLE_MAX", "20.5")

        assert result.status is ParameterValueUpdateStatus.UPDATED
        assert parameter_editor.current_step_parameters["ANGLE_MAX"].get_new_value() == pytest.approx(20.5)

    def test_same_value_returns_unchanged_status(self, parameter_editor) -> None:
        parameter_editor.current_step_parameters = {"ANGLE_MAX": ArduPilotParameter("ANGLE_MAX", Par(10.0, "comment"))}

        result = parameter_editor.update_parameter_value("ANGLE_MAX", "10.0")

        assert result.status is ParameterValueUpdateStatus.UNCHANGED

    def test_out_of_range_requests_confirmation(self, parameter_editor) -> None:
        parameter_editor.current_step_parameters = {
            "ANGLE_MAX": ArduPilotParameter(
                "ANGLE_MAX",
                Par(5.0, "comment"),
                metadata={"min": 0.0, "max": 10.0},
            )
        }

        result = parameter_editor.update_parameter_value("ANGLE_MAX", "15.0")

        assert result.status is ParameterValueUpdateStatus.CONFIRM_OUT_OF_RANGE
        assert "should be smaller" in (result.message or "")

    def test_out_of_range_accepts_when_confirmation_skipped(self, parameter_editor) -> None:
        parameter = ArduPilotParameter(
            "ANGLE_MAX",
            Par(5.0, "comment"),
            metadata={"min": 0.0, "max": 10.0},
        )
        parameter_editor.current_step_parameters = {"ANGLE_MAX": parameter}

        result = parameter_editor.update_parameter_value("ANGLE_MAX", "15.0", include_range_check=False)

        assert result.status is ParameterValueUpdateStatus.UPDATED
        assert parameter.get_new_value() == pytest.approx(15.0)

    def test_invalid_value_returns_error(self, parameter_editor) -> None:
        parameter_editor.current_step_parameters = {"ANGLE_MAX": ArduPilotParameter("ANGLE_MAX", Par(5.0, "comment"))}

        result = parameter_editor.update_parameter_value("ANGLE_MAX", "not-a-number")

        assert result.status is ParameterValueUpdateStatus.ERROR
        assert "must be a number" in (result.message or "")


class TestUnsavedChangesTracking:
    """Test unsaved changes detection for all types of modifications."""

    def test_user_receives_save_prompt_after_editing_parameter_value(self, parameter_editor) -> None:
        """
        User receives a save prompt when they edit a parameter value.

        GIVEN: A user has loaded a parameter file with existing parameters
        WHEN: They change a parameter value in the domain model
        THEN: _has_unsaved_changes should return True
        AND: The user should be prompted to save before closing
        """
        # Arrange: Set up a parameter in the domain model

        parameter_editor.current_file = "test_file.param"
        parameter_editor._local_filesystem.file_parameters = {"test_file.param": ParDict({"PARAM1": Par(1.0, "comment")})}
        parameter_editor.current_step_parameters = {"PARAM1": ArduPilotParameter("PARAM1", Par(1.0, "comment"))}

        # Assert: Initially no changes
        assert not parameter_editor._has_unsaved_changes()

        # Act: User edits parameter value
        parameter_editor.current_step_parameters["PARAM1"].set_new_value("2.0")

        # Assert: Changes detected
        assert parameter_editor._has_unsaved_changes()

    def test_user_receives_save_prompt_after_system_derives_parameters(self, parameter_editor) -> None:
        """
        User receives a save prompt when the system derives parameters.

        GIVEN: A user processes a configuration step
        WHEN: The system derives parameters (forced/computed values) making them dirty
        THEN: _has_unsaved_changes should return True
        AND: The user should be prompted to save before closing
        """
        # Arrange: Set up configuration step processor
        parameter_editor.current_file = "test_file.param"
        parameter_editor._local_filesystem.file_parameters = {"test_file.param": ParDict({"PARAM1": Par(1.0, "comment")})}

        # Create a parameter and mark it as dirty (simulating derived parameter change)
        param = ArduPilotParameter("PARAM1", Par(1.0, "comment"))
        param.set_new_value("2.0")
        param.set_change_reason("Derived value")
        parameter_editor.current_step_parameters = {"PARAM1": param}

        # Assert: Initially no structural changes
        assert not parameter_editor._added_parameters
        assert not parameter_editor._deleted_parameters

        # Assert: Changes detected due to dirty parameter
        assert parameter_editor._has_unsaved_changes()

    def test_user_receives_save_prompt_after_adding_parameter(self, parameter_editor) -> None:
        """
        User receives a save prompt when they add a new parameter.

        GIVEN: A user has loaded a parameter file
        WHEN: They add a new parameter to the file
        THEN: _has_unsaved_changes should return True
        AND: The user should be prompted to save before closing
        """
        # Arrange: Set up initial state
        parameter_editor.current_file = "test_file.param"
        parameter_editor._local_filesystem.file_parameters = {"test_file.param": ParDict({"PARAM1": Par(1.0, "comment")})}
        parameter_editor.current_step_parameters = {"PARAM1": ArduPilotParameter("PARAM1", Par(1.0, "comment"))}
        parameter_editor._flight_controller.fc_parameters = {"PARAM2": 2.0}

        # Assert: Initially no changes
        assert not parameter_editor._has_unsaved_changes()

        # Act: User adds a new parameter
        parameter_editor.add_parameter_to_current_file("PARAM2")

        # Assert: Changes detected
        assert parameter_editor._has_unsaved_changes()

    def test_user_receives_save_prompt_after_deleting_parameter(self, parameter_editor) -> None:
        """
        User receives a save prompt when they delete a parameter.

        GIVEN: A user has loaded a parameter file with parameters
        WHEN: They delete a parameter from the file
        THEN: _has_unsaved_changes should return True
        AND: The user should be prompted to save before closing
        """
        # Arrange: Set up initial state with parameters

        parameter_editor.current_file = "test_file.param"
        parameter_editor._local_filesystem.file_parameters = {
            "test_file.param": ParDict({"PARAM1": Par(1.0, "comment"), "PARAM2": Par(2.0, "comment")})
        }
        parameter_editor.current_step_parameters = {
            "PARAM1": ArduPilotParameter("PARAM1", Par(1.0, "comment")),
            "PARAM2": ArduPilotParameter("PARAM2", Par(2.0, "comment")),
        }

        # Assert: Initially no changes
        assert not parameter_editor._has_unsaved_changes()

        # Act: User deletes a parameter
        parameter_editor.delete_parameter_from_current_file("PARAM2")

        # Assert: Changes detected
        assert parameter_editor._has_unsaved_changes()

    def test_user_not_prompted_when_adding_then_deleting_same_parameter(self, parameter_editor) -> None:
        """
        User is NOT prompted to save when they add then delete the same parameter.

        GIVEN: A user has loaded a parameter file
        WHEN: They add a new parameter
        AND: Then immediately delete that same parameter
        THEN: _has_unsaved_changes should return False (net change is zero)
        AND: The user should NOT be prompted to save
        """
        # Arrange: Set up initial state

        parameter_editor.current_file = "test_file.param"
        parameter_editor._local_filesystem.file_parameters = {"test_file.param": ParDict({"PARAM1": Par(1.0, "comment")})}
        parameter_editor.current_step_parameters = {"PARAM1": ArduPilotParameter("PARAM1", Par(1.0, "comment"))}
        parameter_editor._flight_controller.fc_parameters = {"PARAM2": 2.0}

        # Assert: Initially no changes
        assert not parameter_editor._has_unsaved_changes()

        # Act: User adds a new parameter
        parameter_editor.add_parameter_to_current_file("PARAM2")

        # Assert: Changes detected after add
        assert parameter_editor._has_unsaved_changes()

        # Act: User deletes the same parameter they just added
        parameter_editor.delete_parameter_from_current_file("PARAM2")

        # Assert: No net change, so no unsaved changes
        assert not parameter_editor._has_unsaved_changes()

    def test_user_not_prompted_when_deleting_then_adding_back_same_parameter(self, parameter_editor) -> None:
        """
        User is NOT prompted to save when they delete then re-add the same parameter.

        GIVEN: A user has loaded a parameter file with existing parameters
        WHEN: They delete a parameter
        AND: Then immediately add it back
        THEN: _has_unsaved_changes should return False (net change is zero)
        AND: The user should NOT be prompted to save
        """
        # Arrange: Set up initial state with parameter

        parameter_editor.current_file = "test_file.param"
        parameter_editor._local_filesystem.file_parameters = {"test_file.param": ParDict({"PARAM1": Par(1.0, "comment")})}
        parameter_editor.current_step_parameters = {"PARAM1": ArduPilotParameter("PARAM1", Par(1.0, "comment"))}
        parameter_editor._flight_controller.fc_parameters = {"PARAM1": 1.0}

        # Assert: Initially no changes
        assert not parameter_editor._has_unsaved_changes()

        # Act: User deletes the parameter
        parameter_editor.delete_parameter_from_current_file("PARAM1")

        # Assert: Changes detected after delete
        assert parameter_editor._has_unsaved_changes()

        # Act: User adds it back
        parameter_editor.add_parameter_to_current_file("PARAM1")

        # Assert: No net change (parameter is back), so no unsaved changes
        assert not parameter_editor._has_unsaved_changes()

    def test_user_receives_save_prompt_for_multiple_change_types_combined(self, parameter_editor) -> None:
        """
        User receives a save prompt when multiple types of changes occur.

        GIVEN: A user has loaded a parameter file
        WHEN: They edit a parameter value
        AND: Add a new parameter
        AND: Delete another parameter
        THEN: _has_unsaved_changes should return True
        AND: The user should be prompted to save all changes
        """
        # Arrange: Set up initial state with multiple parameters

        parameter_editor.current_file = "test_file.param"
        parameter_editor._local_filesystem.file_parameters = {
            "test_file.param": ParDict({"PARAM1": Par(1.0, "comment"), "PARAM2": Par(2.0, "comment")})
        }
        parameter_editor.current_step_parameters = {
            "PARAM1": ArduPilotParameter("PARAM1", Par(1.0, "comment")),
            "PARAM2": ArduPilotParameter("PARAM2", Par(2.0, "comment")),
        }
        parameter_editor._flight_controller.fc_parameters = {"PARAM3": 3.0}

        # Assert: Initially no changes
        assert not parameter_editor._has_unsaved_changes()

        # Act: User makes multiple changes
        # 1. Edit existing parameter
        parameter_editor.current_step_parameters["PARAM1"].set_new_value("99.0")
        # 2. Add new parameter
        parameter_editor.add_parameter_to_current_file("PARAM3")
        # 3. Delete parameter
        parameter_editor.delete_parameter_from_current_file("PARAM2")

        # Assert: Changes detected
        assert parameter_editor._has_unsaved_changes()

    def test_user_receives_save_prompt_when_changing_file_with_unsaved_edits(self, parameter_editor) -> None:
        """
        User receives a save prompt when navigating away from a file with unsaved edits.

        GIVEN: A user has edited parameters in the current file
        WHEN: They attempt to navigate to a different parameter file
        THEN: _has_unsaved_changes should return True before navigation
        AND: The system should prompt them to save before changing files
        """
        # Arrange: Set up initial state with edits

        parameter_editor.current_file = "test_file.param"
        parameter_editor._local_filesystem.file_parameters = {"test_file.param": ParDict({"PARAM1": Par(1.0, "comment")})}
        parameter_editor.current_step_parameters = {"PARAM1": ArduPilotParameter("PARAM1", Par(1.0, "comment"))}

        # Make changes
        parameter_editor.current_step_parameters["PARAM1"].set_new_value("2.0")

        # Assert: Changes detected
        assert parameter_editor._has_unsaved_changes()

        # This is where the UI would prompt before calling _repopulate_configuration_step_parameters
        # The test validates that the check returns True so the UI knows to prompt

    def test_tracking_reset_when_navigating_to_new_file(self, parameter_editor) -> None:
        """
        Change tracking resets when user navigates to a new parameter file.

        GIVEN: A user has unsaved changes in the current file
        WHEN: They navigate to a different parameter file (after saving or discarding)
        THEN: The change tracking should reset for the new file
        AND: _has_unsaved_changes should return False for the new file initially
        """
        # Arrange: Set up initial file with changes

        parameter_editor.current_file = "test_file.param"
        parameter_editor._local_filesystem.file_parameters = {
            "test_file.param": ParDict({"PARAM1": Par(1.0, "comment")}),
            "other_file.param": ParDict({"PARAM2": Par(2.0, "comment")}),
        }
        parameter_editor.current_step_parameters = {"PARAM1": ArduPilotParameter("PARAM1", Par(1.0, "comment"))}

        # Set up fc_parameters so add_parameter_to_current_file works
        parameter_editor._flight_controller.fc_parameters = {"PARAM_NEW": 5.0}

        # Make changes
        parameter_editor.add_parameter_to_current_file("PARAM_NEW")

        # Assert: Changes detected
        assert parameter_editor._has_unsaved_changes()

        # Act: Navigate to new file (simulating what _repopulate_configuration_step_parameters does)
        parameter_editor.current_file = "other_file.param"
        parameter_editor._added_parameters.clear()
        parameter_editor._deleted_parameters.clear()
        parameter_editor.current_step_parameters = {"PARAM2": ArduPilotParameter("PARAM2", Par(2.0, "comment"))}

        # Assert: No changes in new file
        assert not parameter_editor._has_unsaved_changes()


class TestDerivedParameterApplication:
    """Test cases for applying derived parameters with validation."""

    def test_user_can_apply_valid_derived_parameters(self, parameter_editor) -> None:
        """
        Test that valid derived parameters are applied correctly.

        GIVEN: A parameter editor with derived parameters to apply
        WHEN: _repopulate_configuration_step_parameters is called
        THEN: Derived parameters should be applied using set_forced_or_derived_value
        """
        # Setup file parameters with a derived parameter
        parameter_editor._local_filesystem.file_parameters = {
            "test_file.param": ParDict({"BATT_CAPACITY": Par(5000.0, "original comment")}),
        }
        parameter_editor.current_file = "test_file.param"

        # Setup derived parameters to be returned by process_configuration_step
        derived_params = ParDict({"BATT_CAPACITY": Par(6000.0, "derived from component editor")})

        # Mock the _config_step_processor to return derived params
        with patch.object(
            parameter_editor._config_step_processor,
            "process_configuration_step",
            return_value=(
                {
                    "BATT_CAPACITY": ArduPilotParameter(
                        "BATT_CAPACITY",
                        Par(5000.0, "original comment"),
                        derived_par=Par(6000.0, "derived from component editor"),
                    )
                },
                [],  # ui_errors
                [],  # ui_infos
                [],  # duplicates_to_remove
                [],  # renames_to_apply
                derived_params,  # derived_params
                set(),  # autoimported_parameters
            ),
        ):
            parameter_editor._repopulate_configuration_step_parameters()

        # Verify the derived value was applied
        assert parameter_editor.current_step_parameters["BATT_CAPACITY"].get_new_value() == 6000.0
        assert parameter_editor.current_step_parameters["BATT_CAPACITY"].change_reason == "derived from component editor"

    def test_user_receives_error_when_derived_param_is_readonly(self, parameter_editor) -> None:
        """
        Test that readonly parameters in derived_params are skipped with error logging.

        GIVEN: A derived parameter that is marked as readonly
        WHEN: _repopulate_configuration_step_parameters attempts to apply it
        THEN: The parameter should be skipped and an error should be logged
        """
        # Setup file parameters with a readonly parameter
        readonly_metadata = {"ReadOnly": True}
        parameter_editor._local_filesystem.file_parameters = {
            "test_file.param": ParDict({"FORMAT_VERSION": Par(16.0, "comment")}),
        }
        parameter_editor.current_file = "test_file.param"

        # Setup derived parameters
        derived_params = ParDict({"FORMAT_VERSION": Par(17.0, "derived comment")})

        # Mock the _config_step_processor
        with (
            patch.object(
                parameter_editor._config_step_processor,
                "process_configuration_step",
                return_value=(
                    {
                        "FORMAT_VERSION": ArduPilotParameter(
                            "FORMAT_VERSION",
                            Par(16.0, "comment"),
                            metadata=readonly_metadata,
                            derived_par=Par(17.0, "derived comment"),
                        )
                    },
                    [],  # ui_errors
                    [],  # ui_infos
                    [],  # duplicates_to_remove
                    [],  # renames_to_apply
                    derived_params,  # derived_params
                    set(),  # autoimported_parameters
                ),
            ),
            patch("ardupilot_methodic_configurator.data_model_parameter_editor.logging_error") as mock_log_error,
        ):
            parameter_editor._repopulate_configuration_step_parameters()

        # Verify error was logged
        mock_log_error.assert_any_call(
            "Failed to apply derived parameter %s: %s",
            "FORMAT_VERSION",
            "Readonly parameters cannot be forced or derived.",
        )

        # Verify value was NOT changed (still original)
        assert parameter_editor.current_step_parameters["FORMAT_VERSION"].get_new_value() == 17.0  # Constructor applied it

    def test_user_receives_error_when_derived_param_not_marked_as_forced_or_derived(self, parameter_editor) -> None:
        """
        Test that parameters in derived_params that aren't marked as forced/derived are skipped.

        GIVEN: A parameter in derived_params that is not marked as forced or derived
        WHEN: _repopulate_configuration_step_parameters attempts to apply it
        THEN: The parameter should be skipped and an error should be logged
        """
        parameter_editor._local_filesystem.file_parameters = {
            "test_file.param": ParDict({"PARAM1": Par(1.0, "comment")}),
        }
        parameter_editor.current_file = "test_file.param"

        # Setup derived parameters - but the parameter itself is NOT marked as derived
        derived_params = ParDict({"PARAM1": Par(2.0, "fake derived")})

        with (
            patch.object(
                parameter_editor._config_step_processor,
                "process_configuration_step",
                return_value=(
                    {
                        "PARAM1": ArduPilotParameter(
                            "PARAM1",
                            Par(1.0, "comment"),  # Regular parameter, NOT derived
                        )
                    },
                    [],
                    [],
                    [],
                    [],
                    derived_params,
                    set(),
                ),
            ),
            patch("ardupilot_methodic_configurator.data_model_parameter_editor.logging_error") as mock_log_error,
        ):
            parameter_editor._repopulate_configuration_step_parameters()

        # Verify error was logged
        mock_log_error.assert_any_call(
            "Failed to apply derived parameter %s: %s",
            "PARAM1",
            "This method is only for forced or derived parameters.",
        )

    def test_user_can_see_derived_param_added_when_not_in_file(self, parameter_editor) -> None:
        """
        Test that derived parameters not yet in the file are added to the GUI and tracked for saving.

        GIVEN: A derived parameter that doesn't exist in self.current_step_parameters (not in file)
        WHEN: _repopulate_configuration_step_parameters attempts to apply it
        THEN: The parameter should be added to current_step_parameters and tracked in _added_parameters
        """
        parameter_editor._local_filesystem.file_parameters = {
            "test_file.param": ParDict({}),
        }
        parameter_editor.current_file = "test_file.param"

        # Setup derived parameters with a parameter that won't be in self.current_step_parameters
        derived_params = ParDict({"NONEXISTENT_PARAM": Par(999.0, "comment")})

        with patch.object(
            parameter_editor._config_step_processor,
            "process_configuration_step",
            return_value=(
                {},  # Empty parameters dict
                [],
                [],
                [],
                [],
                derived_params,
                set(),
            ),
        ):
            parameter_editor._repopulate_configuration_step_parameters()

        # Verify parameter was added to the GUI and tracked for saving
        assert "NONEXISTENT_PARAM" in parameter_editor.current_step_parameters
        assert "NONEXISTENT_PARAM" in parameter_editor._added_parameters

    def test_user_can_see_forced_param_added_when_not_in_file(self, parameter_editor) -> None:
        """
        Test that forced parameters not yet in the file are added to the GUI and tracked for saving.

        GIVEN: A forced parameter that doesn't exist in file_parameters
        WHEN: _repopulate_configuration_step_parameters runs
        THEN: The parameter appears in current_step_parameters and _added_parameters
        """
        parameter_editor._local_filesystem.file_parameters = {
            "test_file.param": ParDict({}),
        }
        parameter_editor.current_file = "test_file.param"
        forced_par = Par(1.0, "Force-set reason")
        parameter_editor._local_filesystem.forced_parameters = {"test_file.param": ParDict({"NEW_FORCED": forced_par})}
        parameter_editor._local_filesystem.configuration_steps = {"test_file.param": {}}
        mock_ap_param = MagicMock()

        with (
            patch.object(
                parameter_editor._config_step_processor,
                "process_configuration_step",
                return_value=({}, [], [], set(), [], ParDict(), set()),
            ),
            patch.object(
                parameter_editor._config_step_processor,
                "create_ardupilot_parameter",
                return_value=mock_ap_param,
            ),
        ):
            parameter_editor._repopulate_configuration_step_parameters()

        assert "NEW_FORCED" in parameter_editor.current_step_parameters
        assert parameter_editor.current_step_parameters["NEW_FORCED"] is mock_ap_param
        assert "NEW_FORCED" in parameter_editor._added_parameters

    def test_autoimported_parameter_is_tracked_for_saving(self, parameter_editor) -> None:
        """
        Auto-imported parameters trigger the normal save workflow.

        GIVEN: A configuration step adds a non-default FC parameter automatically
        WHEN: The step is repopulated and the user confirms saving changes
        THEN: The imported parameter is treated as an unsaved file change
        AND: The current file is exported through the normal save path
        """
        parameter_editor.current_file = "test_file.param"
        parameter_editor._last_time_asked_to_save = 0.0
        autoimported = ArduPilotParameter("AUTO_IMPORTED", Par(2.0), fc_value=2.0)
        with patch.object(
            parameter_editor._config_step_processor,
            "process_configuration_step",
            return_value=({"AUTO_IMPORTED": autoimported}, [], [], set(), [], ParDict(), {"AUTO_IMPORTED"}),
        ):
            parameter_editor._repopulate_configuration_step_parameters()

        assert parameter_editor._has_unsaved_changes()

        with patch.object(parameter_editor, "_export_current_file") as mock_export:
            assert (
                parameter_editor.handle_write_changes_workflow(
                    annotate_params_into_files=False,
                    ask_user_confirmation=MagicMock(return_value=True),
                )
                is True
            )

        mock_export.assert_called_once_with(annotate_doc=False)

    def test_connected_editor_delegates_plugin_model_creation_to_registry(self, parameter_editor) -> None:
        """The editor supplies shared dependencies without importing concrete plugin models."""
        parameter_editor._flight_controller.master = MagicMock()
        expected_model = MagicMock()

        with patch("ardupilot_methodic_configurator.data_model_parameter_editor.plugin_factory") as mock_factory:
            mock_factory.is_registered.return_value = True
            mock_factory.create_model.return_value = expected_model
            result = parameter_editor.create_plugin_data_model(PLUGIN_AHRS_ORIENTATION)

        assert result is expected_model
        context = mock_factory.create_model.call_args.args[1]
        assert context.flight_controller is parameter_editor._flight_controller
        assert context.local_filesystem is parameter_editor._local_filesystem
        assert context.parameter_editor is parameter_editor

    @pytest.mark.parametrize("plugin_name", ["unknown_plugin", "", None])
    def test_user_sees_an_error_for_unsupported_plugin_name(self, parameter_editor, plugin_name) -> None:
        """
        The editor raises a clear error for unsupported plugin names.

        GIVEN: Any flight controller connection state
        WHEN: An unknown plugin name is requested
        THEN: A ValueError is raised with the plugin name in the message
        """
        with pytest.raises(ValueError, match=f"Unsupported plugin name: {plugin_name}"):
            parameter_editor.create_plugin_data_model(plugin_name)


class TestEditorStateInitialization:
    """Test behaviors related to the flight controller state and plugin initialization."""

    def test_system_returns_empty_vehicle_type_when_fc_info_is_missing(self, parameter_editor) -> None:
        """
        System returns an empty vehicle type string when Flight Controller info is absent.

        GIVEN: A parameter editor whose Flight Controller reports no info object
        WHEN: The connected_vehicle_type property is accessed
        THEN: It should return an empty string rather than raising an error
        """
        # Arrange: Remove FC info
        parameter_editor._flight_controller.info = None

        # Act
        vehicle_type = parameter_editor.connected_vehicle_type

        # Assert
        assert vehicle_type == ""

    def test_system_returns_false_for_mavftp_support_when_fc_info_is_missing(self, parameter_editor) -> None:
        """
        System reports no MAVFTP support when Flight Controller info is absent.

        GIVEN: A parameter editor whose Flight Controller reports no info object
        WHEN: The is_mavftp_supported property is accessed
        THEN: It should return False rather than raising an error
        """
        # Arrange: Remove FC info
        parameter_editor._flight_controller.info = None

        # Act
        mavftp_support = parameter_editor.is_mavftp_supported

        # Assert
        assert mavftp_support is False

    @pytest.mark.parametrize(
        "plugin_name",
        [
            PLUGIN_MOTOR_TEST,
            PLUGIN_BATTERY_MONITOR,
            PLUGIN_COMPASS_CALIBRATION,
            PLUGIN_AHRS_ORIENTATION,
            PLUGIN_ESC_RPM_SCALE,
        ],
    )
    def test_system_returns_none_for_known_plugin_when_fc_is_disconnected(self, parameter_editor, plugin_name: str) -> None:
        """
        System refuses to create a plugin data model when the Flight Controller is disconnected.

        GIVEN: A Flight Controller with no active connection (master=None, no parameters)
        WHEN: The system attempts to create a plugin data model for a known plugin
        THEN: It should return None instead of raising
        """
        # Arrange: Simulate a fully disconnected FC
        parameter_editor._flight_controller.master = None
        parameter_editor._flight_controller.fc_parameters = {}

        with patch("ardupilot_methodic_configurator.data_model_parameter_editor.plugin_factory") as mock_factory:
            mock_factory.is_registered.return_value = True
            result = parameter_editor.create_plugin_data_model(plugin_name)

        # Assert
        assert result is None
        mock_factory.create_model.assert_not_called()

    def test_servo_output_plugin_model_is_available_without_a_flight_controller(self, parameter_editor) -> None:
        """Offline servo-output recommendations remain available in a disconnected project."""
        parameter_editor._flight_controller.master = None
        parameter_editor._flight_controller.fc_parameters = {}
        expected_model = MagicMock()

        with patch("ardupilot_methodic_configurator.data_model_parameter_editor.plugin_factory") as mock_factory:
            mock_factory.is_registered.return_value = True
            mock_factory.requires_flight_controller.return_value = False
            mock_factory.create_model.return_value = expected_model

            result = parameter_editor.create_plugin_data_model(PLUGIN_SERVO_OUT)

        assert result is expected_model
        mock_factory.requires_flight_controller.assert_called_once_with(PLUGIN_SERVO_OUT)
        mock_factory.create_model.assert_called_once()

    def test_system_counts_missing_fc_parameter_as_failed_copy(self, parameter_editor) -> None:
        """
        System counts a missing current-step parameter as a failed copy and logs an error.

        GIVEN: A parameter editor whose current step contains no parameters
        WHEN: _update_parameters_from_fc_values receives a value for an unknown parameter
        THEN: It should report one failed copy and zero successful updates
        """
        # Arrange: Empty current step
        parameter_editor.current_step_parameters = {}

        # Act
        with patch("ardupilot_methodic_configurator.data_model_parameter_editor.logging_error"):
            result = parameter_editor._update_parameters_from_fc_values({"MISSING_PARAM": 1.0})

        # Assert
        assert result == FcParameterCopyResult(failed=1)

    def test_system_counts_type_error_as_failed_copy(self, parameter_editor) -> None:
        """
        System counts a TypeError from set_new_value as a failed copy.

        GIVEN: A current step parameter whose set_new_value raises TypeError
        WHEN: _update_parameters_from_fc_values supplies a value that triggers the error
        THEN: It should report one failed copy and zero successful updates
        """
        # Arrange: Parameter that rejects the value
        mock_param = MagicMock()
        mock_param.set_new_value.side_effect = TypeError("bad type")
        parameter_editor.current_step_parameters = {"P1": mock_param}

        # Act: None is not a legal float string, which will cause a TypeError path
        result = parameter_editor._update_parameters_from_fc_values({"P1": None})

        # Assert
        assert result == FcParameterCopyResult(failed=1)


class TestWorkflowEdgeCases:
    """Test user interactions related to file reading, writing, and navigation."""

    def test_system_reraises_fatal_errors_during_imu_calibration(self, parameter_editor) -> None:
        """
        System ensures fatal errors like SystemExit are not swallowed during IMU calibration.

        GIVEN: A user initiating an IMU temperature calibration
        WHEN: A fatal SystemExit occurs while reloading parameter files after the calibration
        THEN: The UI error callback should be triggered with a descriptive title and message
        AND: The SystemExit should be re-raised to halt execution
        """
        # Arrange: The file matches the expected calibration output filename so the workflow runs
        parameter_editor._local_filesystem.tempcal_imu_result_param_tuple.return_value = ("a", "b")
        parameter_editor._local_filesystem.read_params_from_files.side_effect = ParamFileError("fatal")
        mock_show_err = MagicMock()

        # Act + Assert: ParamFileError is re-raised
        with patch("ardupilot_methodic_configurator.data_model_parameter_editor.IMUfit"), pytest.raises(ParamFileError):
            parameter_editor.handle_imu_temperature_calibration_workflow(
                "a", MagicMock(return_value=True), MagicMock(return_value="log.bin"), MagicMock(), mock_show_err
            )

        # Assert: UI error callback received the correct descriptive title and the exception message
        mock_show_err.assert_called_once_with("Fatal error reading parameter files", "fatal")

    def test_system_copies_fc_values_when_user_confirms(self, parameter_editor) -> None:
        """
        System copies FC values to the file when the user selects Yes in the dialog.

        GIVEN: The current step has FC values that differ from the saved file
        WHEN: The user confirms the copy dialog
        THEN: _update_parameters_from_fc_values is called with the relevant parameters
        AND: The workflow returns True
        """
        # Arrange
        with (
            patch.object(parameter_editor, "_should_copy_fc_values_to_file", return_value=(True, {"P": 1.0}, "SomeTool")),
            patch.object(
                parameter_editor,
                "_update_parameters_from_fc_values",
                return_value=FcParameterCopyResult(copied=1),
            ) as mock_update,
        ):
            mock_ask = MagicMock(return_value=True)

            # Act
            result = parameter_editor.handle_copy_fc_values_workflow("step.param", mock_ask, MagicMock())

        # Assert
        assert result is True
        mock_update.assert_called_once_with({"P": 1.0})

    def test_external_change_source_is_translated_in_copy_prompt(self, parameter_editor) -> None:
        """
        Translate the configured external change source shown to the user.

        GIVEN: A step requires changes by an external tool
        WHEN: The copy confirmation prompt is shown
        THEN: The tool description is passed through gettext before display
        """
        with (
            patch.object(parameter_editor, "_should_copy_fc_values_to_file", return_value=(True, {"P": 1.0}, "SomeTool")),
            patch(
                "ardupilot_methodic_configurator.data_model_parameter_editor._",
                side_effect=lambda value: f"translated:{value}",
            ) as translate,
        ):
            mock_ask = MagicMock(return_value=False)
            result = parameter_editor.handle_copy_fc_values_workflow("step.param", mock_ask, MagicMock())

        assert result is False
        assert "translated:SomeTool" in mock_ask.call_args.args[1]
        translate.assert_any_call("SomeTool")

    def test_user_is_told_when_fc_values_are_already_up_to_date(self, parameter_editor) -> None:
        """
        User is told when the confirmed FC values already match the file.

        GIVEN: The user confirms copying FC values and every value is unchanged
        WHEN: The copy workflow processes the values
        THEN: The user is told that the parameters are already up to date
        """
        with (
            patch.object(parameter_editor, "_should_copy_fc_values_to_file", return_value=(True, {"P": 1.0}, "SomeTool")),
            patch.object(
                parameter_editor,
                "_update_parameters_from_fc_values",
                return_value=FcParameterCopyResult(unchanged=1),
            ),
        ):
            mock_ask = MagicMock(return_value=True)
            mock_show_info = MagicMock()

            result = parameter_editor.handle_copy_fc_values_workflow("step.param", mock_ask, mock_show_info)

        assert result is True
        mock_show_info.assert_called_once_with(
            "Parameters already up to date",
            "FC values already match step.param.",
        )

    def test_user_is_told_when_fc_values_fail_to_copy(self, parameter_editor) -> None:
        """
        User is told when confirmed FC values cannot be copied.

        GIVEN: The user confirms copying FC values and the copy operation fails
        WHEN: The copy workflow processes the values
        THEN: The user is told that no parameters were copied
        """
        with (
            patch.object(parameter_editor, "_should_copy_fc_values_to_file", return_value=(True, {"P": 1.0}, "SomeTool")),
            patch.object(
                parameter_editor,
                "_update_parameters_from_fc_values",
                return_value=FcParameterCopyResult(failed=1),
            ),
        ):
            mock_ask = MagicMock(return_value=True)
            mock_show_info = MagicMock()

            result = parameter_editor.handle_copy_fc_values_workflow("step.param", mock_ask, mock_show_info)

        assert result is True
        mock_show_info.assert_called_once_with(
            "No parameters copied",
            "No FC values could be copied to step.param.",
        )

    def test_system_skips_copy_when_user_declines(self, parameter_editor) -> None:
        """
        System leaves the file unchanged when the user declines the copy dialog.

        GIVEN: The current step has FC values that differ from the saved file
        WHEN: The user declines the copy dialog
        THEN: _update_parameters_from_fc_values is NOT called
        AND: The workflow returns False
        """
        # Arrange
        with (
            patch.object(parameter_editor, "_should_copy_fc_values_to_file", return_value=(True, {"P": 1.0}, "SomeTool")),
            patch.object(parameter_editor, "_update_parameters_from_fc_values", return_value=True) as mock_update,
        ):
            mock_ask = MagicMock(return_value=False)

            # Act
            result = parameter_editor.handle_copy_fc_values_workflow("step.param", mock_ask, MagicMock())

        # Assert
        assert result is False
        mock_update.assert_not_called()

    def test_system_aborts_copy_workflow_when_no_values_need_copying(self, parameter_editor) -> None:
        """
        System aborts the FC copy workflow silently if no parameters require updating.

        GIVEN: A user triggering the copy workflow
        WHEN: The system determines no values need to be copied
        THEN: It should abort and return False without ever prompting the user
        """
        # Arrange: No copy is needed
        with patch.object(parameter_editor, "_should_copy_fc_values_to_file", return_value=(False, None, None)):
            mock_ask = MagicMock()

            # Act
            result = parameter_editor.handle_copy_fc_values_workflow("step.param", mock_ask, MagicMock())

        # Assert
        assert result is False
        mock_ask.assert_not_called()

    @pytest.mark.parametrize(
        ("unsaved", "annotate", "expected"),
        [
            (True, False, True),  # Unsaved changes exist → export triggered
            (False, False, False),  # No changes, no annotation → nothing exported
            (False, True, True),  # Annotation forced → export triggered even without changes
        ],
    )
    def test_system_exports_file_when_unsaved_changes_or_annotation_required(
        self, parameter_editor, unsaved: bool, annotate: bool, expected: bool
    ) -> None:
        """
        System exports the file when there are unsaved changes or annotation is forced.

        GIVEN: Varying combinations of unsaved state and annotation requirements
        WHEN: The write changes workflow is triggered
        THEN: _export_current_file is called exactly once if changes need persisting
        AND: The workflow returns True only when the export took place
        """
        with (
            patch.object(parameter_editor, "_has_unsaved_changes", return_value=unsaved),
            patch.object(parameter_editor, "_export_current_file") as mock_export,
        ):
            # Act
            result = parameter_editor.handle_write_changes_workflow(
                annotate_params_into_files=annotate, ask_user_confirmation=MagicMock(return_value=True)
            )

        # Assert return value
        assert result is expected

        # Assert side-effect: file exported iff a change needed persisting
        if expected:
            mock_export.assert_called_once_with(annotate_doc=annotate)
        else:
            mock_export.assert_not_called()

    def test_system_delegates_error_and_info_messages_to_ui_callbacks(self, parameter_editor) -> None:
        """
        System correctly routes backend messages to frontend UI callbacks during file changes.

        GIVEN: A file change that generates internal errors and info messages
        WHEN: The repopulate step executes
        THEN: The provided show_error callback is triggered with the exact error title and message
        AND: The provided show_info callback is triggered with the exact info title and message
        """
        # Arrange
        parameter_editor.current_file = "old.param"
        parameter_editor._local_filesystem.jump_possible.return_value = {}
        parameter_editor._local_filesystem.get_download_url_and_local_filename.return_value = (None, None)
        mock_err = MagicMock()
        mock_info = MagicMock()

        # Act
        with patch.object(
            parameter_editor,
            "_repopulate_configuration_step_parameters",
            return_value=([("ErrTitle", "ErrMsg")], [("InfoTitle", "InfoMsg")]),
        ):
            parameter_editor.handle_param_file_change_workflow(
                selected_file="new.param",
                forced=False,
                gui_complexity="normal",
                auto_open_documentation=False,
                handle_imu_temp_cal=MagicMock(),
                handle_copy_fc_values=MagicMock(return_value=False),
                handle_upload_file=MagicMock(),
                ask_confirmation=MagicMock(return_value=False),
                show_error=mock_err,
                show_info=mock_info,
            )

        # Assert: callbacks received the correct arguments
        mock_err.assert_called_once_with("ErrTitle", "ErrMsg")
        mock_info.assert_called_once_with("InfoTitle", "InfoMsg")

    @pytest.mark.parametrize(
        ("jump_choice", "gui_complexity", "expected_file", "expect_asked"),
        [
            (True, "normal", "dest.param", True),  # User confirmed → jump
            (False, "normal", "src.param", True),  # User declined → stay
            (None, "simple", "dest.param", False),  # Simple GUI → auto-jump, no prompt
        ],
    )
    def test_system_navigates_to_destination_based_on_gui_complexity_and_user_choice(
        self, parameter_editor, jump_choice: bool | None, gui_complexity: str, expected_file: str, expect_asked: bool
    ) -> None:
        """
        System navigates the user to a destination file based on GUI mode and user confirmation.

        GIVEN: A file that has a valid jump destination
        WHEN: The jump workflow is triggered under different GUI complexities and user answers
        THEN: For simple GUI the jump is automatic without asking the user
        AND: For normal GUI the user is asked and the destination reflects the choice
        """
        # Arrange: One available jump destination
        parameter_editor._local_filesystem.jump_possible.return_value = {"dest.param": "Skip ahead?"}
        parameter_editor._local_filesystem.file_parameters = {"src.param": ParDict(), "dest.param": ParDict()}
        mock_ask = MagicMock(return_value=jump_choice)

        # Act
        result = parameter_editor._handle_file_jump_workflow("src.param", gui_complexity, mock_ask)

        # Assert: destination
        assert result == expected_file

        # Assert: whether the user was prompted
        if expect_asked:
            mock_ask.assert_called_once()
        else:
            mock_ask.assert_not_called()

    def test_system_skips_download_when_no_url_is_configured(self, parameter_editor) -> None:
        """
        System returns True immediately when a config step has no associated download URL.

        GIVEN: A config step with no URL entry in the filesystem
        WHEN: The download-check workflow runs
        THEN: It should return True (no download needed) without prompting the user
        """
        # Arrange: No URL configured
        parameter_editor._local_filesystem.get_download_url_and_local_filename.return_value = (None, None)
        mock_ask = MagicMock()

        # Act
        parameter_editor._download_files_for_step("01_setup.param", mock_ask, MagicMock())

        # Assert: No download was needed
        mock_ask.assert_not_called()

    def test_system_skips_download_when_file_already_exists_locally(self, parameter_editor) -> None:
        """
        An existing file needs no download prompt.

        GIVEN: A config step with a URL but the corresponding file already exists locally
        WHEN: The download-check workflow runs
        THEN: It should continue without prompting the user
        """
        # Arrange: URL exists but file is already present
        parameter_editor._local_filesystem.get_download_url_and_local_filename.return_value = (
            "https://example.com/f.param",
            "f.param",
        )
        parameter_editor._local_filesystem.vehicle_configuration_file_exists.return_value = True
        mock_ask = MagicMock()

        # Act
        parameter_editor._download_files_for_step("01_setup.param", mock_ask, MagicMock())

        # Assert
        mock_ask.assert_not_called()


class TestParameterUploadNavigation:
    """Test user interactions when uploading parameters to the Flight Controller."""

    def test_system_completes_upload_workflow_silently_when_all_parameters_validate(self, parameter_editor) -> None:
        """
        System finishes the upload workflow without error prompts when all values reach the FC.

        GIVEN: A set of parameters that upload successfully and match after re-download
        WHEN: upload_selected_params_workflow is called
        THEN: The retry callback is never triggered
        AND: _write_current_file is called to persist the upload record
        """
        # Arrange: FC already has the expected value so validation passes
        parameter_editor._flight_controller.fc_parameters = {"P1": 1.0}

        mock_retry = MagicMock()
        mock_write = MagicMock()

        with patch.multiple(
            parameter_editor,
            upload_parameters_that_require_reset_workflow=MagicMock(return_value=(False, set(), True)),
            _upload_parameters_to_fc=MagicMock(return_value=1),
            download_flight_controller_parameters=MagicMock(return_value=({"P1": 1.0}, {})),
            _write_current_file=mock_write,
            _export_fc_params_missing_or_different=MagicMock(),
        ):
            # Act
            result = parameter_editor.upload_selected_params_workflow(
                {"P1": Par(1.0)},
                ask_confirmation=MagicMock(return_value=True),
                ask_retry_cancel=mock_retry,
                show_error=MagicMock(),
            )

        # Assert: no retry dialog shown, file was written
        mock_retry.assert_not_called()
        assert result is True
        mock_write.assert_called_once()

    def test_system_logs_upload_and_verification_duration(self, parameter_editor) -> None:
        """Log the elapsed time after uploaded parameters have been verified."""
        parameter_editor._flight_controller.fc_parameters = {"P1": 1.0}

        with (
            patch(
                "ardupilot_methodic_configurator.data_model_parameter_editor.perf_counter",
                side_effect=(100.0, 100.123),
            ),
            patch("ardupilot_methodic_configurator.data_model_parameter_editor.logging_info") as mock_log,
            patch.multiple(
                parameter_editor,
                upload_parameters_that_require_reset_workflow=MagicMock(return_value=(False, set(), True)),
                _upload_parameters_to_fc=MagicMock(return_value=1),
                download_flight_controller_parameters=MagicMock(return_value=({"P1": 1.0}, {})),
                _write_current_file=MagicMock(),
            ),
        ):
            result = parameter_editor.upload_selected_params_workflow(
                {"P1": Par(1.0)},
                ask_confirmation=MagicMock(return_value=True),
                ask_retry_cancel=MagicMock(),
                show_error=MagicMock(),
            )

        assert result is True
        mock_log.assert_any_call(
            "Uploaded and verified %(parameter_count)d parameters in %(duration_ms)d ms",
            {"parameter_count": 1, "duration_ms": 123},
        )

    def test_system_prompts_retry_when_parameter_validation_finds_mismatch(self, parameter_editor) -> None:
        """
        System asks the user to retry when uploaded values do not match the re-downloaded FC state.

        GIVEN: Parameters that were uploaded but their values are mismatched after re-download
        WHEN: upload_selected_params_workflow is called
        THEN: The ask_retry_cancel callback is invoked exactly once with a descriptive message
        AND: The current step is not marked as successfully uploaded when the user cancels
        """
        # Arrange: FC value differs from what was uploaded so validation will fail
        parameter_editor._flight_controller.fc_parameters = {"P1": 1.0}

        mock_retry = MagicMock(return_value=False)  # User chooses not to retry
        mock_write = MagicMock()

        with patch.multiple(
            parameter_editor,
            upload_parameters_that_require_reset_workflow=MagicMock(return_value=(False, set(), True)),
            _upload_parameters_to_fc=MagicMock(return_value=1),
            download_flight_controller_parameters=MagicMock(return_value=({"P1": 2.0}, {})),
            _write_current_file=mock_write,
            _export_fc_params_missing_or_different=MagicMock(),
        ):
            # Act
            result = parameter_editor.upload_selected_params_workflow(
                {"P1": Par(1.0)},
                ask_confirmation=MagicMock(return_value=True),
                ask_retry_cancel=mock_retry,
                show_error=MagicMock(),
            )

        # Assert: retry dialog was presented exactly once
        mock_retry.assert_called_once()
        assert result is False
        mock_write.assert_not_called()
        assert parameter_editor._at_least_one_changed is False

    def test_system_fails_upload_when_all_parameter_writes_fail(self, parameter_editor) -> None:
        """
        Do not mark a configuration step uploaded after every write fails.

        GIVEN a selected parameter whose FC write fails
        WHEN the managed upload workflow validates the FC state
        THEN it reports failure and does not persist the upload marker
        """
        mock_retry = MagicMock(return_value=False)
        mock_write = MagicMock()

        with patch.multiple(
            parameter_editor,
            upload_parameters_that_require_reset_workflow=MagicMock(return_value=(False, set(), True)),
            _upload_parameters_to_fc=MagicMock(return_value=0),
            download_flight_controller_parameters=MagicMock(return_value=({"P1": 2.0}, {})),
            _write_current_file=mock_write,
        ):
            result = parameter_editor.upload_selected_params_workflow(
                {"P1": Par(1.0)},
                ask_confirmation=MagicMock(return_value=True),
                ask_retry_cancel=mock_retry,
                show_error=MagicMock(),
            )

        assert result is False
        mock_retry.assert_called_once()
        mock_write.assert_not_called()

    @pytest.mark.parametrize(
        ("snapshot", "message_fragment"),
        [
            ({}, "The upload could not be verified."),
            ({"PARAM1": 2.0}, "PARAM1"),
        ],
    )
    def test_user_cannot_verify_an_upload_with_cached_values(
        self,
        parameter_editor: ParameterEditor,
        mock_flight_controller: MagicMock,
        tmp_path: Path,
        snapshot: dict[str, float],
        message_fragment: str,
    ) -> None:
        """
        Require fresh readback matching the requested value before marking the step uploaded.

        GIVEN: The FC cache already contains the requested value
        WHEN: Readback fails or reports a different value and the user cancels the retry
        THEN: The editor reports the reason and leaves the step unmarked
        """
        parameter_editor._local_filesystem.vehicle_dir = tmp_path
        mock_flight_controller.fc_parameters = {"PARAM1": 1.0}
        mock_flight_controller.download_params.return_value = (snapshot, ParDict())
        ask_retry_cancel = MagicMock(return_value=False)

        result = parameter_editor.upload_selected_params_workflow(
            {"PARAM1": Par(1.0)},
            ask_confirmation=MagicMock(return_value=True),
            ask_retry_cancel=ask_retry_cancel,
            show_error=MagicMock(),
        )

        assert result is False
        ask_retry_cancel.assert_called_once()
        assert message_fragment in ask_retry_cancel.call_args.args[1]
        parameter_editor._local_filesystem.write_last_uploaded_filename.assert_not_called()

    @pytest.mark.parametrize(
        ("fc_val", "upload_val", "expect_mismatch"),
        [
            (1.0, 1.0, False),  # Values match → no mismatch
            (2.0, 1.0, True),  # Values differ → mismatch flagged
            (None, 1.0, True),  # Parameter absent from FC → mismatch flagged
        ],
    )
    def test_system_accurately_validates_uploaded_parameters_against_fc(
        self, parameter_editor, fc_val: float | None, upload_val: float, expect_mismatch: bool
    ) -> None:
        """
        System identifies mismatches between uploaded values and actual FC values.

        GIVEN: An uploaded parameter with a specific value
        WHEN: Compared against the live Flight Controller value after re-download
        THEN: The parameter is flagged as mismatched when values differ or the parameter is absent
        AND: It is not flagged when the FC confirms the expected value
        """
        # Arrange: Set (or omit) the FC value
        fc_parameters = {"P1": fc_val} if fc_val is not None else {}

        # Act
        mismatched = parameter_editor._validate_uploaded_parameters({"P1": Par(upload_val)}, fc_parameters)

        # Assert
        assert ("P1" in mismatched) is expect_mismatch

    def test_system_reports_upload_progress_for_each_parameter(self, parameter_editor) -> None:
        """
        System invokes the progress callback for every parameter it attempts to upload.

        GIVEN: Two parameters scheduled for upload
        WHEN: _upload_parameters_to_fc iterates through them
        THEN: The progress callback is called exactly twice
        AND: The method returns the count of successfully uploaded parameters
        """
        # Arrange
        parameter_editor._flight_controller.fc_parameters = {}
        mock_prog = MagicMock()

        # Act
        with patch.object(parameter_editor, "_update_tuning_report"):
            count = parameter_editor._upload_parameters_to_fc({"P1": Par(1.0), "P2": Par(2.0)}, MagicMock(), mock_prog)

        # Assert: progress called per parameter and return value reflects success count
        assert mock_prog.call_count == 2
        assert count == 2

    def test_system_halts_upload_and_reports_error_on_communication_failure(self, parameter_editor) -> None:
        """
        System stops uploading and triggers the error UI when the FC rejects a parameter.

        GIVEN: A Flight Controller that returns a failure response for set_param
        WHEN: _upload_parameters_to_fc attempts to upload one parameter
        THEN: The show_error callback is invoked with a descriptive message
        AND: The method returns 0 (no parameters were successfully uploaded)
        """
        # Arrange: FC rejects all writes
        parameter_editor._flight_controller.fc_parameters = {}
        parameter_editor._flight_controller.set_param.return_value = (False, "comm error")
        mock_err = MagicMock()

        # Act
        with patch.object(parameter_editor, "_update_tuning_report"):
            count = parameter_editor._upload_parameters_to_fc({"P1": Par(1.0)}, show_error=mock_err, progress_callback=None)

        # Assert
        assert count == 0
        mock_err.assert_called_once()

    def test_system_excludes_failed_reboot_parameters_from_uploaded_list(self, parameter_editor) -> None:
        """
        System does not mark a reboot-required parameter as uploaded when its write to the FC fails.

        GIVEN: A parameter flagged as RebootRequired in the documentation
        WHEN: The FC rejects the write during the reset workflow
        THEN: reset_required is False (no reboot was triggered)
        AND: The parameter does not appear in the uploaded parameters dict
        """
        # Arrange: Parameter requires reboot; FC rejects the write
        parameter_editor._flight_controller.fc_parameters = {}
        parameter_editor._local_filesystem.doc_dict = {"FMT": {"RebootRequired": True}}
        parameter_editor._flight_controller.set_param.return_value = (False, "err")

        # Act
        reset_required, uploaded_params, reset_succeeded = parameter_editor.upload_parameters_that_require_reset_workflow(
            {"FMT": Par(1.0)}, MagicMock(), MagicMock()
        )

        # Assert
        assert reset_required is False
        assert reset_succeeded is True
        assert "FMT" not in uploaded_params


class TestParameterManagementBehavior:
    """Test user interactions when editing, adding, or removing parameters."""

    def test_add_parameter_raises_when_already_in_file(self, parameter_editor) -> None:
        """
        User receives an error when adding a parameter that already exists in the file.

        GIVEN: A parameter file containing P1
        WHEN: The user attempts to add P1 again
        THEN: InvalidParameterNameError is raised with a message indicating duplication
        """
        # Arrange
        parameter_editor.current_file = "f.param"
        parameter_editor._local_filesystem.file_parameters = {"f.param": ParDict({"P1": Par(1.0)})}
        parameter_editor._deleted_parameters = set()

        # Act + Assert
        with pytest.raises(InvalidParameterNameError, match="already exists"):
            parameter_editor.add_parameter_to_current_file("P1")

    def test_add_parameter_raises_when_already_added_this_session(self, parameter_editor) -> None:
        """
        User receives an error when adding a parameter that was already added this session.

        GIVEN: A parameter P2 that was added earlier in the same session
        WHEN: The user attempts to add P2 again
        THEN: InvalidParameterNameError is raised
        """
        # Arrange: P2 was added earlier; the current file has no P2 on disk
        parameter_editor.current_file = "f.param"
        parameter_editor._local_filesystem.file_parameters = {"f.param": ParDict()}
        parameter_editor._added_parameters = {"P2"}

        # Act + Assert
        with pytest.raises(InvalidParameterNameError):
            parameter_editor.add_parameter_to_current_file("P2")

    def test_add_parameter_raises_when_no_fc_and_no_docs(self, parameter_editor) -> None:
        """
        User receives an error when no FC is connected and no documentation file exists.

        GIVEN: No flight controller connected and no apm.pdef.xml documentation available
        WHEN: The user attempts to add an unknown parameter
        THEN: OperationNotPossibleError is raised explaining prerequisites are missing
        """
        # Arrange: Both data sources unavailable
        parameter_editor.current_file = "f.param"
        parameter_editor._local_filesystem.file_parameters = {"f.param": ParDict()}
        parameter_editor._added_parameters = set()
        parameter_editor._deleted_parameters = set()
        parameter_editor._flight_controller.master = None
        parameter_editor._flight_controller.fc_parameters = {}
        parameter_editor._local_filesystem.doc_dict = {}

        # Act + Assert
        with pytest.raises(OperationNotPossibleError):
            parameter_editor.add_parameter_to_current_file("UNKNOWN_PARAM")

    def test_system_falls_back_to_fc_parameters_when_docs_missing(self, parameter_editor) -> None:
        """
        System populates the add-parameter list from the live FC when XML documentation is absent.

        GIVEN: An FC with parameters P1 and P2, but no apm.pdef.xml documentation
        WHEN: The user opens the Add Parameter dialog
        THEN: Both FC parameters appear in the suggestions
        AND: The list is sorted alphabetically
        AND: Parameters already in the current step are excluded
        """
        # Arrange: No docs; FC has P1 and P2; current step is empty
        parameter_editor._local_filesystem.doc_dict = {}
        parameter_editor._flight_controller.fc_parameters = {"P1": 1.0, "P2": 2.0}
        parameter_editor._flight_controller.master = MagicMock()
        parameter_editor.current_step_parameters = {}

        # Act
        result = parameter_editor.get_possible_add_param_names()

        # Assert: both params present and list is sorted
        assert "P1" in result
        assert "P2" in result
        assert result == sorted(result)

    def test_add_parameter_falls_back_to_docs_when_fc_lacks_parameter(self, parameter_editor) -> None:
        """
        Adding a parameter should still work from docs when the live FC cache does not contain it.

        GIVEN: A connected FC whose cached parameters omit CUST_ROT1_ROLL
        WHEN: The parameter is added to the current file
        THEN: The editor creates it from the default documented value instead of raising
        """
        parameter_editor.current_file = "f.param"
        parameter_editor._local_filesystem.file_parameters = {"f.param": ParDict()}
        parameter_editor._added_parameters = set()
        parameter_editor._deleted_parameters = set()
        parameter_editor._flight_controller.fc_parameters = {"AHRS_ORIENTATION": 0.0}
        parameter_editor._local_filesystem.doc_dict = {"CUST_ROT1_ROLL": {"min": -180.0, "max": 180.0}}
        parameter_editor._local_filesystem.param_default_dict = ParDict({"CUST_ROT1_ROLL": Par(123.45, "")})

        added = parameter_editor.add_parameter_to_current_file("CUST_ROT1_ROLL")

        assert added is True
        assert "CUST_ROT1_ROLL" in parameter_editor.current_step_parameters
        assert parameter_editor.current_step_parameters["CUST_ROT1_ROLL"].get_new_value() == pytest.approx(123.45)

    def test_add_parameter_raises_combined_error_when_fc_connected_and_docs_missing(self, parameter_editor) -> None:
        """
        Adding an unknown parameter should raise a combined FC/docs error when both sources are present.

        GIVEN: A connected FC and a loaded apm.pdef.xml that both lack UNKNOWN_PARAM
        WHEN: The parameter is added to the current file
        THEN: InvalidParameterNameError mentions both FC and apm.pdef.xml
        """
        parameter_editor.current_file = "f.param"
        parameter_editor._local_filesystem.file_parameters = {"f.param": ParDict()}
        parameter_editor._added_parameters = set()
        parameter_editor._deleted_parameters = set()
        parameter_editor._flight_controller.fc_parameters = {"AHRS_ORIENTATION": 0.0}
        parameter_editor._local_filesystem.doc_dict = {"CUST_ROT1_ROLL": {"min": -180.0, "max": 180.0}}

        with pytest.raises(InvalidParameterNameError, match=r"flight controller or apm\.pdef\.xml"):
            parameter_editor.add_parameter_to_current_file("UNKNOWN_PARAM")

    def test_add_parameters_classifies_outcomes_into_added_skipped_and_failed(self, parameter_editor) -> None:
        """
        System categorises bulk-add outcomes into three distinct lists.

        GIVEN: A request to add three parameters where one succeeds, one is skipped, and one fails
        WHEN: add_parameters_to_current_file is called
        THEN: The added list contains the successful parameter
        AND: The skipped list contains the skipped parameter
        AND: The failed list contains the failing parameter
        """

        def fake_add(name: str) -> bool:
            if name == "ADDED":
                return True
            if name == "SKIPPED":
                return False
            msg = "duplicate"
            raise InvalidParameterNameError(msg)

        with patch.object(parameter_editor, "add_parameter_to_current_file", side_effect=fake_add):
            added, skipped, failed = parameter_editor.add_parameters_to_current_file(["ADDED", "SKIPPED", "FAILED"])

        # Assert: each name lands in the correct bucket
        assert added == ["ADDED"]
        assert skipped == ["SKIPPED"]
        assert failed == ["FAILED"]

    def test_bulk_feedback_returns_info_title_and_message_when_all_skipped(self) -> None:
        """
        System returns an info-level message with a descriptive title when all parameters already exist.

        GIVEN: A bulk add where no parameters succeeded or failed — all were skipped
        WHEN: generate_bulk_add_feedback_message is called
        THEN: The message type is "info"
        AND: The title indicates no changes were made
        AND: The message mentions the skipped count
        """
        # Act
        msg_type, title, message = ParameterEditor.generate_bulk_add_feedback_message([], ["S1", "S2"], [])

        # Assert
        assert msg_type == "info"
        assert title  # Non-empty title
        assert "2" in message  # Count reflected in message

    def test_bulk_feedback_returns_error_title_and_message_when_only_failures(self) -> None:
        """
        System returns an error-level message when parameters failed and none were added.

        GIVEN: A bulk add where some parameters failed (and some were skipped) but none succeeded
        WHEN: generate_bulk_add_feedback_message is called
        THEN: The message type is "error"
        AND: The title is non-empty
        AND: The failed parameter name appears in the message
        """
        # Act
        msg_type, title, message = ParameterEditor.generate_bulk_add_feedback_message([], ["S"], ["F1"])

        # Assert
        assert msg_type == "error"
        assert title
        assert "F1" in message

    def test_bulk_feedback_returns_warning_title_and_message_on_partial_success(self) -> None:
        """
        System returns a warning-level message on partial success when some parameters were skipped.

        GIVEN: A bulk add where one parameter was added successfully but another was skipped
        WHEN: generate_bulk_add_feedback_message is called
        THEN: The message type is "warning"
        AND: The title is non-empty
        AND: Both the added and skipped names appear in the message
        """
        # Act
        msg_type, title, message = ParameterEditor.generate_bulk_add_feedback_message(["A1"], ["S1"], [])

        # Assert
        assert msg_type == "warning"
        assert title
        assert "1" in message  # Added count reflected
        assert "S1" in message  # Skipped name listed

    def test_system_tracks_renamed_parameters_during_repopulation(self, parameter_editor) -> None:
        """
        System marks the old name as deleted and the new name as added when a parameter is renamed.

        GIVEN: A configuration step that renames OLD to NEW
        WHEN: The step is repopulated
        THEN: OLD appears in _deleted_parameters
        AND: NEW appears in _added_parameters
        AND: NEW is present in current_step_parameters
        """
        # Arrange
        parameter_editor.current_file = "test.param"
        parameter_editor._local_filesystem.file_parameters = {"test.param": ParDict({"OLD": Par(1.0)})}
        mock_new_param = MagicMock()

        # Act
        with (
            patch.object(
                parameter_editor._config_step_processor,
                "process_configuration_step",
                return_value=({"OLD": MagicMock()}, [], [], [], [("OLD", "NEW")], ParDict(), set()),
            ),
            patch.object(parameter_editor._config_step_processor, "create_ardupilot_parameter", return_value=mock_new_param),
        ):
            parameter_editor._repopulate_configuration_step_parameters()

        # Assert: tracking sets and runtime state are all updated
        assert "OLD" in parameter_editor._deleted_parameters
        assert "NEW" in parameter_editor._added_parameters
        assert "NEW" in parameter_editor.current_step_parameters

    def test_system_applies_derived_parameter_reason_during_repopulation(self, parameter_editor) -> None:
        """
        System records the derivation reason on the parameter object when it is auto-derived.

        GIVEN: A configuration step that derives parameter DER with a reason string
        WHEN: The step is repopulated
        THEN: set_forced_or_derived_change_reason is called on DER with the correct reason
        """
        # Arrange
        parameter_editor.current_file = "test.param"
        parameter_editor._local_filesystem.file_parameters = {"test.param": ParDict()}
        mock_der = MagicMock()
        mock_der.is_manual_override = False

        # Act
        with patch.object(
            parameter_editor._config_step_processor,
            "process_configuration_step",
            return_value=({"DER": mock_der}, [], [], [], [], ParDict({"DER": Par(2.0, "because math")}), set()),
        ):
            parameter_editor._repopulate_configuration_step_parameters()

        # Assert: reason written onto the parameter object
        mock_der.set_forced_or_derived_change_reason.assert_called_with("because math")

    def test_system_flags_out_of_range_value_with_error_status_and_title(self, parameter_editor) -> None:
        """
        System returns an ERROR result with a non-empty title when a value falls outside its valid range.

        GIVEN: A parameter whose set_new_value raises ParameterOutOfRangeError
        WHEN: The user submits a value that triggers the error
        THEN: The result status is ERROR
        AND: The result title is a non-empty string describing the problem
        """
        # Arrange: Parameter rejects the value as out of range
        mock_param = MagicMock()
        mock_param.set_new_value.side_effect = ParameterOutOfRangeError("999 exceeds maximum")
        parameter_editor.current_step_parameters = {"P1": mock_param}

        # Act
        result = parameter_editor.update_parameter_value("P1", "999", include_range_check=False)

        # Assert
        assert result.status == ParameterValueUpdateStatus.ERROR
        assert result.title  # Non-empty descriptive title

    def test_system_returns_only_parameters_that_differ_from_fc_values(self, parameter_editor) -> None:
        """
        System exposes only parameters whose values differ from those on the Flight Controller.

        GIVEN: Two current step parameters where only one differs from the FC
        WHEN: get_different_parameters is called
        THEN: Only the differing parameter appears in the result
        AND: The matching parameter is excluded
        """
        # Arrange: processor returns only "DIFF" as different
        mock_diff = MagicMock()
        mock_same = MagicMock()
        parameter_editor.current_step_parameters = {"DIFF": mock_diff, "SAME": mock_same}

        with patch.object(
            parameter_editor._config_step_processor,
            "filter_different_parameters",
            return_value={"DIFF": mock_diff},
        ):
            result = parameter_editor.get_different_parameters()

        # Assert: matching parameter is absent, differing parameter is present
        assert "DIFF" in result
        assert "SAME" not in result

    def test_system_returns_empty_summary_when_fc_has_no_annotated_parameters(self, parameter_editor) -> None:
        """
        System returns an empty dict for the parameter summary when FC annotation yields nothing.

        GIVEN: A Flight Controller whose parameters produce no annotated entries
        WHEN: _generate_parameter_summary is called
        THEN: An empty dict is returned without raising
        """
        # Arrange: annotation step returns empty
        parameter_editor._local_filesystem.annotate_intermediate_comments_to_param_dict.return_value = {}

        # Act
        result = parameter_editor._generate_parameter_summary()

        # Assert
        assert result == {}

    @pytest.mark.parametrize(
        ("text", "expected_level", "expect_tooltip_contains"),
        [
            ("999% something", 0, "not available"),  # > 100 → clamped to 0
            ("80% mandatory", 80, "80%"),  # Valid → parsed correctly
            ("0% optional", 0, "0%"),  # Zero boundary → valid
            ("100% required", 100, "100%"),  # 100 boundary → valid
        ],
    )
    def test_system_parses_mandatory_level_percentage_from_text(
        self, parameter_editor, text: str, expected_level: int, expect_tooltip_contains: str
    ) -> None:
        """
        System extracts the mandatory level percentage and a descriptive tooltip from text.

        GIVEN: A documentation string that may or may not start with a valid percentage
        WHEN: parse_mandatory_level_percentage is called
        THEN: The numeric level matches the extracted (or clamped) value
        AND: The tooltip string contains the expected substring
        """
        # Act
        level, tooltip = parameter_editor.parse_mandatory_level_percentage(text)

        # Assert
        assert level == expected_level
        assert expect_tooltip_contains in tooltip


class TestComponentEditorIntegration:
    """Tests for the embedded component editor data-sync methods added by the inline component editor feature."""

    def test_system_returns_component_name_for_current_step(self, parameter_editor: ParameterEditor) -> None:
        """
        System returns the component name associated with the current configuration step.

        GIVEN: The current step has a "component" field of "Battery"
        WHEN: get_current_component() is called
        THEN: "Battery" is returned
        """
        # Arrange
        parameter_editor._local_filesystem.get_component.return_value = "Battery"
        parameter_editor.current_file = "11_battery.param"

        # Act
        result = parameter_editor.get_current_component()

        # Assert
        assert result == "Battery"
        parameter_editor._local_filesystem.get_component.assert_called_once_with("11_battery.param")

    def test_system_returns_none_when_step_has_no_component(self, parameter_editor: ParameterEditor) -> None:
        """
        System returns None when the current step has no associated component.

        GIVEN: The current step has no "component" field
        WHEN: get_current_component() is called
        THEN: None is returned
        """
        parameter_editor._local_filesystem.get_component.return_value = None
        parameter_editor.current_file = "01_safety.param"

        assert parameter_editor.get_current_component() is None

    def test_system_detects_unsaved_component_changes(self, parameter_editor: ParameterEditor) -> None:
        """
        System correctly delegates unsaved-changes detection to the vehicle_components_fs layer.

        GIVEN: vehicle_components_fs.has_unsaved_changes() returns True
        WHEN: _has_component_unsaved_changes() is called
        THEN: True is returned
        """
        parameter_editor._local_filesystem.vehicle_components_fs.has_unsaved_changes.return_value = True

        assert parameter_editor._has_component_unsaved_changes() is True

    def test_system_reports_no_unsaved_changes_when_in_sync_with_disk(self, parameter_editor: ParameterEditor) -> None:
        """
        System correctly reports no unsaved changes when in-memory data matches disk.

        GIVEN: vehicle_components_fs.has_unsaved_changes() returns False
        WHEN: _has_component_unsaved_changes() is called
        THEN: False is returned
        """
        parameter_editor._local_filesystem.vehicle_components_fs.has_unsaved_changes.return_value = False

        assert parameter_editor._has_component_unsaved_changes() is False


class TestPluginSelection:
    """Tests for plugin selection and conditional plugin evaluation."""

    def test_system_returns_plugin_without_condition_when_guard_is_true(self, parameter_editor: ParameterEditor) -> None:
        """
        System returns plugin metadata when plugin 'if' condition evaluates to true.

        GIVEN: A step plugin with an 'if' condition based on vehicle_components
        WHEN: get_plugin() is called and the condition evaluates to true
        THEN: The plugin metadata is returned without the 'if' key
        """
        parameter_editor._local_filesystem.get_plugin.return_value = {
            "if": "vehicle_components['ESC']['ESC->FC Telemetry']['Protocol'] == 'Scripting'",
            "name": "esc_rpm_scale",
            "placement": "left",
        }
        parameter_editor._config_step_processor.variables = {
            "vehicle_components": {"ESC": {"ESC->FC Telemetry": {"Protocol": "Scripting"}}}
        }

        result = parameter_editor.get_plugin("09_esc_telemetry.param")

        assert result == {"name": "esc_rpm_scale", "placement": "left"}

    def test_system_returns_none_when_plugin_guard_is_false(self, parameter_editor: ParameterEditor) -> None:
        """
        System hides plugin when plugin 'if' condition evaluates to false.

        GIVEN: A step plugin with an 'if' condition based on vehicle_components
        WHEN: get_plugin() is called and the condition evaluates to false
        THEN: None is returned
        """
        parameter_editor._local_filesystem.get_plugin.return_value = {
            "if": "vehicle_components['ESC']['ESC->FC Telemetry']['Protocol'] == 'Scripting'",
            "name": "esc_rpm_scale",
            "placement": "left",
        }
        parameter_editor._config_step_processor.variables = {
            "vehicle_components": {"ESC": {"ESC->FC Telemetry": {"Protocol": "ESC Telemetry"}}}
        }

        result = parameter_editor.get_plugin("09_esc_telemetry.param")

        assert result is None

    def test_system_returns_unconditional_plugin_as_is(self, parameter_editor: ParameterEditor) -> None:
        """
        System keeps backwards compatibility for plugins without an 'if' condition.

        GIVEN: A step plugin without an 'if' condition
        WHEN: get_plugin() is called
        THEN: The plugin metadata is returned unchanged
        """
        plugin = {"name": "motor_test", "placement": "left"}
        parameter_editor._local_filesystem.get_plugin.return_value = plugin

        result = parameter_editor.get_plugin("20_esc.param")

        assert result == plugin

    def test_system_saves_vehicle_components_with_current_in_memory_data(self, parameter_editor: ParameterEditor) -> None:
        """
        System passes the current in-memory vehicle-components dict to the filesystem save call.

        GIVEN: vehicle_components_fs.data holds a non-empty dict
        WHEN: save_vehicle_components() is called
        THEN: save_vehicle_components_json_data is called with that exact dict
        AND: the return value signals no error (is_error is False, message is empty)
        """
        in_memory_data = {"Components": {"Battery": {"Specifications": {"Volt per cell max": 4.2}}}}
        parameter_editor._local_filesystem.vehicle_components_fs.data = in_memory_data
        parameter_editor._local_filesystem.save_vehicle_components_json_data.return_value = (False, "")

        is_error, msg = parameter_editor.save_vehicle_components()

        parameter_editor._local_filesystem.save_vehicle_components_json_data.assert_called_once_with(
            in_memory_data, parameter_editor._local_filesystem.vehicle_dir
        )
        assert is_error is False
        assert msg == ""

    def test_system_aborts_save_when_vehicle_components_data_is_none(self, parameter_editor: ParameterEditor) -> None:
        """
        System returns an error and does NOT write to disk when vehicle_components_fs.data is None.

        GIVEN: vehicle_components_fs.data is None (file was never loaded)
        WHEN: save_vehicle_components() is called
        THEN: save_vehicle_components_json_data is NOT called (no overwrite with empty data)
        AND: the return value signals an error
        """
        parameter_editor._local_filesystem.vehicle_components_fs.data = None

        is_error, msg = parameter_editor.save_vehicle_components()

        parameter_editor._local_filesystem.save_vehicle_components_json_data.assert_not_called()
        assert is_error is True
        assert msg  # non-empty error message


class TestConfigurationStepNumbering:
    """Test the derivation of the last configuration step number from the files on disk."""

    def test_user_progress_bar_uses_the_highest_step_number_found_on_disk(self, parameter_editor: ParameterEditor) -> None:
        """
        Progress reporting is based on the highest numbered file actually present.

        GIVEN: Parameter files numbered out of order on disk
        WHEN: The last configuration step number is requested
        THEN: The highest step number plus one is returned
        """
        parameter_editor._local_filesystem.configuration_phases = {"Tune": MagicMock()}
        parameter_editor._local_filesystem.file_parameters = {
            "02_second.param": {},
            "24_last.param": {},
            "11_middle.param": {},
        }

        assert parameter_editor.get_last_configuration_step_number() == 25

    def test_user_sees_no_step_number_when_no_file_is_numbered(self, parameter_editor: ParameterEditor) -> None:
        """
        No step number is reported when the files on disk carry no numeric prefix.

        GIVEN: Parameter files without a leading two digit number
        WHEN: The last configuration step number is requested
        THEN: None is returned
        """
        parameter_editor._local_filesystem.configuration_phases = {"Tune": MagicMock()}
        parameter_editor._local_filesystem.file_parameters = {"custom.param": {}, "x.param": {}}

        assert parameter_editor.get_last_configuration_step_number() is None

    def test_user_sees_no_step_number_when_no_configuration_phase_exists(self, parameter_editor: ParameterEditor) -> None:
        """
        No step number is reported when the project defines no configuration phase.

        GIVEN: A project without configuration phases
        WHEN: The last configuration step number is requested
        THEN: None is returned even though numbered files exist
        """
        parameter_editor._local_filesystem.configuration_phases = {}
        parameter_editor._local_filesystem.file_parameters = {"24_last.param": {}}

        assert parameter_editor.get_last_configuration_step_number() is None


class TestStepMetadataAccessors:
    """Test the step and parameter metadata accessors used by callers outside the data model."""

    @staticmethod
    def _use_real_phase_arithmetic(parameter_editor, tmp_path, phases: dict, file_parameters: dict) -> None:
        """Feed the real phase-range computation of ConfigurationSteps into the editor's filesystem mock."""
        steps = ConfigurationSteps(str(tmp_path), "ArduCopter")
        steps.configuration_phases = phases
        parameter_editor._local_filesystem.configuration_phases = phases
        parameter_editor._local_filesystem.file_parameters = file_parameters
        parameter_editor._local_filesystem.get_sorted_phases_with_end_and_weight = steps.get_sorted_phases_with_end_and_weight

    def test_user_sees_the_phase_whose_step_range_contains_the_step(self, parameter_editor, tmp_path) -> None:
        """
        A step is reported under the phase whose step range contains its number.

        GIVEN: A project with a Setup phase (steps 0-9) and a Tune phase (steps 10-24)
        WHEN: The phases of steps 5 and 12 are requested
        THEN: Setup and Tune are returned respectively
        """
        self._use_real_phase_arithmetic(
            parameter_editor,
            tmp_path,
            {"Setup": {"start": 0}, "Tune": {"start": 10}},
            {"00_default.param": {}, "24_last.param": {}},
        )

        assert parameter_editor.get_phase_for_step("05_setup.param") == "Setup"
        assert parameter_editor.get_phase_for_step("12_tune.param") == "Tune"

    def test_user_sees_the_phase_of_a_project_with_only_step_zero(self, parameter_editor, tmp_path) -> None:
        """
        The phase of the only step of a project is reported.

        GIVEN: A project whose only parameter file is 00_default.param
        WHEN: The phase of that file is requested
        THEN: The phase containing step 0 is returned instead of None
        """
        self._use_real_phase_arithmetic(parameter_editor, tmp_path, {"Setup": {"start": 0}}, {"00_default.param": {}})

        assert parameter_editor.get_phase_for_step("00_default.param") == "Setup"

    def test_user_sees_no_phase_for_a_step_without_a_number(self, parameter_editor) -> None:
        """
        A file without a numeric prefix belongs to no phase.

        GIVEN: A parameter file whose name has no leading step number
        WHEN: Its phase is requested
        THEN: None is returned
        """
        assert parameter_editor.get_phase_for_step("custom.param") is None

    def test_manual_override_and_change_reason_reject_unknown_parameters(self, parameter_editor) -> None:
        """
        Changing an unknown parameter is refused instead of silently ignored.

        GIVEN: A current step that does not contain the parameter
        WHEN: A manual override or change reason is set for it
        THEN: InvalidParameterNameError is raised
        """
        parameter_editor.current_step_parameters = {}

        with pytest.raises(InvalidParameterNameError):
            parameter_editor.set_manual_override("MISSING", enabled=True)
        with pytest.raises(InvalidParameterNameError):
            parameter_editor.set_change_reason("MISSING", "reason")

    def test_step_definition_copy_does_not_alter_project_configuration(self, parameter_editor) -> None:
        """
        Edits to a returned step definition stay local to the caller.

        GIVEN: A configuration step with a forced parameter
        WHEN: The caller changes the returned definition
        THEN: The project configuration keeps its original value
        """
        parameter_editor._local_filesystem.configuration_steps = {"01_first.param": {"forced_parameters": {"A": 1}}}

        definition = parameter_editor.get_configuration_step_definition("01_first.param")
        definition["forced_parameters"]["A"] = 2

        assert parameter_editor._local_filesystem.configuration_steps["01_first.param"]["forced_parameters"]["A"] == 1


class TestDocumentationPresentation:
    """Test the documentation texts and links exposed to the documentation frame."""

    def test_user_opens_every_available_documentation_link_at_once(self, parameter_editor: ParameterEditor) -> None:
        """
        All configured documentation links for a step are opened in the browser.

        GIVEN: A step with a wiki, an external tool and a blog URL
        WHEN: The user opens the documentation
        THEN: The three URLs are opened
        """
        urls = {"wiki": "https://wiki", "external_tool": "https://tool", "blog": "https://blog"}
        with (
            patch.object(parameter_editor, "get_documentation_text_and_url", lambda key, _f: ("text", urls[key])),
            patch("ardupilot_methodic_configurator.data_model_parameter_editor.webbrowser_open_url") as mock_open,
        ):
            parameter_editor.open_documentation_in_browser("10_step.param")

        opened_urls = [call.args[0] if call.args else call.kwargs.get("url") for call in mock_open.call_args_list]
        assert opened_urls == [
            "https://wiki",
            "https://tool",
            "https://blog",
        ]

    def test_user_is_not_sent_to_a_browser_when_no_documentation_url_exists(self, parameter_editor: ParameterEditor) -> None:
        """
        No browser window is opened for a step that has no documentation URL.

        GIVEN: A step whose documentation URLs are all empty
        WHEN: The user opens the documentation
        THEN: No browser call is made
        """
        with (
            patch.object(parameter_editor, "get_documentation_text_and_url", return_value=("text", "")),
            patch("ardupilot_methodic_configurator.data_model_parameter_editor.webbrowser_open_url") as mock_open,
        ):
            parameter_editor.open_documentation_in_browser("10_step.param")

        mock_open.assert_not_called()

    def test_user_sees_both_why_and_why_now_explanations_in_the_tooltip(self, parameter_editor: ParameterEditor) -> None:
        """
        The tooltip combines the why and the why-now rationale of the current step.

        GIVEN: A step defining both a why and a why_now text
        WHEN: The tooltip is requested
        THEN: Both texts appear in the returned tooltip
        """
        parameter_editor._local_filesystem.get_seq_tooltip_text.side_effect = lambda _f, key: {
            "why": "it matters",
            "why_now": "do it now",
        }[key]

        tooltip = parameter_editor.get_why_why_now_tooltip()

        assert "it matters" in tooltip
        assert "do it now" in tooltip

    def test_user_sees_an_empty_tooltip_when_the_step_documents_no_rationale(self, parameter_editor: ParameterEditor) -> None:
        """
        The tooltip stays empty when the step documents neither why nor why-now.

        GIVEN: A step with empty why and why_now texts
        WHEN: The tooltip is requested
        THEN: An empty string is returned
        """
        parameter_editor._local_filesystem.get_seq_tooltip_text.return_value = ""

        assert parameter_editor.get_why_why_now_tooltip() == ""

    def test_user_sees_the_current_file_name_in_the_documentation_title(self, parameter_editor: ParameterEditor) -> None:
        """
        The documentation frame title names the file being configured.

        GIVEN: A selected configuration file
        WHEN: The documentation frame title is requested
        THEN: The file name appears in the title
        """
        parameter_editor.current_file = "10_step.param"

        assert "10_step.param" in parameter_editor.get_documentation_frame_title()

    def test_user_sees_a_generic_documentation_title_when_no_file_is_selected(self, parameter_editor: ParameterEditor) -> None:
        """
        A generic title is shown when no configuration file is selected.

        GIVEN: No current file
        WHEN: The documentation frame title is requested
        THEN: A non-empty generic title without a file name is returned
        """
        parameter_editor.current_file = ""

        title = parameter_editor.get_documentation_frame_title()

        assert title
        assert ".param" not in title


class TestVehicleComponentsSynchronisation:
    """Test how edited component data is synchronised back into the filesystem store."""

    def test_user_edits_are_applied_in_place_so_derived_parameters_stay_live(self, parameter_editor: ParameterEditor) -> None:
        """
        Component edits update the existing dict object instead of replacing it.

        GIVEN: The expression evaluator holds a reference to the Components dict
        WHEN: The user saves edited components
        THEN: The evaluator still sees the same object, now carrying the new values
        """
        components = {"Battery": {"Specifications": {"Volt per cell max": 4.2}}}
        parameter_editor._local_filesystem.vehicle_components_fs.data = {"Components": components}
        parameter_editor._config_step_processor.variables = {"vehicle_components": components}

        parameter_editor.update_vehicle_components({"Battery": {"Specifications": {"Volt per cell max": 4.35}}})

        assert parameter_editor._config_step_processor.variables["vehicle_components"] is components
        assert components["Battery"]["Specifications"]["Volt per cell max"] == 4.35

    def test_system_resyncs_a_stale_evaluator_reference_instead_of_crashing(self, parameter_editor: ParameterEditor) -> None:
        """
        A stale evaluator reference is repointed at the live dict rather than raising.

        GIVEN: The evaluator points at a different dict than the filesystem store
        WHEN: The user saves edited components
        THEN: The evaluator is repointed at the live dict and the edit is applied
        """
        live = {"Battery": {}}
        parameter_editor._local_filesystem.vehicle_components_fs.data = {"Components": live}
        parameter_editor._config_step_processor.variables = {"vehicle_components": {"stale": True}}

        parameter_editor.update_vehicle_components({"Frame": {}})

        assert parameter_editor._config_step_processor.variables["vehicle_components"] is live
        assert live == {"Frame": {}}

    def test_system_creates_the_components_key_when_the_project_has_none(self, parameter_editor: ParameterEditor) -> None:
        """
        Component data is stored even when the project file carries no Components key yet.

        GIVEN: A loaded vehicle components file without a Components key
        WHEN: The user saves edited components
        THEN: The Components key is created with the edited values
        """
        parameter_editor._local_filesystem.vehicle_components_fs.data = {"Format version": 1}

        parameter_editor.update_vehicle_components({"Frame": {"Specifications": {}}})

        assert parameter_editor._local_filesystem.vehicle_components_fs.data["Components"] == {"Frame": {"Specifications": {}}}

    def test_system_ignores_component_edits_when_no_project_file_is_loaded(self, parameter_editor: ParameterEditor) -> None:
        """
        Component edits are dropped when no vehicle components file has been loaded.

        GIVEN: No loaded vehicle components data
        WHEN: The user saves edited components
        THEN: Nothing is stored and no exception is raised
        """
        parameter_editor._local_filesystem.vehicle_components_fs.data = None

        parameter_editor.update_vehicle_components({"Frame": {}})

        assert parameter_editor._local_filesystem.vehicle_components_fs.data is None

    def test_user_can_revert_component_edits_to_the_last_saved_version(self, parameter_editor: ParameterEditor) -> None:
        """
        Reverting restores the components dict in place so evaluators keep working.

        GIVEN: A user who edited components without saving
        WHEN: The user reverts the changes
        THEN: The filesystem restores the Components key in place
        """
        parameter_editor.revert_vehicle_components()

        parameter_editor._local_filesystem.vehicle_components_fs.revert_key_in_place.assert_called_once_with("Components")


class TestPluginAvailability:
    """Test which plugins are offered to the user for a given configuration step."""

    @pytest.mark.parametrize(
        ("live_parameters", "saved_enable", "connected", "expected"),
        [
            ({"Q_ENABLE": 0.0, "Q_FRAME_CLASS": 0.0}, None, True, False),
            ({"Q_ENABLE": 0.0, "Q_FRAME_CLASS": 1.0}, 1.0, True, False),
            ({"Q_ENABLE": 1.0, "Q_FRAME_CLASS": 1.0}, None, True, True),
            ({"Q_FRAME_CLASS": 1.0}, 1.0, True, False),
            ({"Q_FRAME_CLASS": 1.0}, None, True, False),
            ({}, 1.0, False, True),
            ({}, 0.0, False, False),
            ({}, None, False, False),
            ({"Q_ENABLE": 2.0}, 0.0, True, True),
            ({"Q_ENABLE": 1.0}, 0.0, True, True),
            ({}, 1.0, True, False),
            ({}, 2.0, True, False),
            ({}, 2.0, False, True),
            ({"Q_ENABLE": 1.0}, 0.0, False, False),
            ({"Q_ENABLE": 0.0}, 2.0, False, True),
        ],
    )
    def test_quadplane_gated_servo_assistant_requires_quadplane_enable(
        self,
        parameter_editor: ParameterEditor,
        live_parameters: dict[str, float],
        saved_enable: float | None,
        connected: bool,
        expected: bool,
    ) -> None:
        """A Q_ENABLE plugin condition uses live Q_ENABLE or explicit saved offline evidence."""
        _ = self
        saved_functions = ParDict({"SERVO1_FUNCTION": Par(70), "SERVO2_FUNCTION": Par(4)})
        parameter_editor._local_filesystem.get_plugin.return_value = dict(QUADPLANE_GATED_SERVO_OUT_PLUGIN)
        parameter_editor._local_filesystem.vehicle_type = "ArduPlane"
        parameter_editor._local_filesystem.file_parameters = {"11_servo_outputs.param": saved_functions}
        if saved_enable is not None:
            parameter_editor._local_filesystem.file_parameters["15_board_orientation.param"] = ParDict(
                {"Q_ENABLE": Par(saved_enable)}
            )
        parameter_editor._flight_controller.master = object() if connected else None
        parameter_editor._flight_controller.fc_parameters = live_parameters
        parameter_editor._config_step_processor.variables = {}

        with patch("ardupilot_methodic_configurator.data_model_parameter_editor.logging_warning") as mock_warning:
            plugin = parameter_editor.get_plugin("11_servo_outputs.param")
        mock_warning.assert_not_called()

        assert (plugin == {"name": PLUGIN_SERVO_OUT, "placement": "left"}) is expected
        assert parameter_editor._local_filesystem.file_parameters["11_servo_outputs.param"] == saved_functions
        assert parameter_editor._flight_controller.fc_parameters == live_parameters
        parameter_editor._flight_controller.set_param.assert_not_called()

    @pytest.mark.parametrize("filename", ["11_servo_outputs.param", "custom_outputs.param"])
    def test_servo_condition_refreshes_sources_without_mutating_project(
        self, parameter_editor: ParameterEditor, filename: str
    ) -> None:
        """
        The JSON policy follows current connection and saved values, even on a renamed step.

        GIVEN: A project with real compounding and a conditional servo plugin
        WHEN: Live values, saved values and the link change repeatedly
        THEN: Availability follows the selected source without writes or context mutation
        """
        _ = self
        plugin = dict(QUADPLANE_GATED_SERVO_OUT_PLUGIN)
        fs = parameter_editor._local_filesystem
        fs.get_plugin.return_value = plugin
        fs.compound_params.side_effect = lambda **kwargs: LocalFilesystem.compound_params(fs, **kwargs)
        saved = ParDict({"SERVO1_FUNCTION": Par(70), "Q_FRAME_CLASS": Par(1)})
        fs.file_parameters = {"00_default.param": ParDict({"Q_ENABLE": Par(2)}), filename: saved}
        parameter_editor._config_step_processor.variables = {
            "fc_parameters": {"Q_ENABLE": 2},
            "saved_parameters": {"Q_ENABLE": 2},
            "is_fc_link_connected": True,
            "vehicle_components": {"Frame": {"Specifications": {"Frame class": "Quad"}}},
        }
        original_variables = parameter_editor._config_step_processor.variables.copy()
        fc = parameter_editor._flight_controller
        # link, live, explicitly saved, expected; None removes the saved key.
        transitions = [
            (False, {"Q_ENABLE": 1}, None, False),  # defaults and stale live values are not evidence
            (False, {"Q_ENABLE": 0}, 2, True),
            (True, {}, 2, False),
            (True, {"Q_ENABLE": 0}, 2, False),
            (True, {"Q_ENABLE": 2}, 0, True),
            (False, {"Q_ENABLE": 2}, 0, False),
            (False, {}, 1, True),
            (True, {"Q_ENABLE": 1}, None, True),
        ]
        for connected, live, saved_enable, expected in transitions:
            fc.master = object() if connected else None
            fc.fc_parameters = live
            saved.pop("Q_ENABLE", None)
            if saved_enable is not None:
                saved["Q_ENABLE"] = Par(saved_enable)
            with patch("ardupilot_methodic_configurator.data_model_parameter_editor.logging_warning") as warning:
                assert (parameter_editor.get_plugin(filename) is not None) is expected
            warning.assert_not_called()
            assert saved["SERVO1_FUNCTION"].value == 70
            assert fs.file_parameters["00_default.param"]["Q_ENABLE"].value == 2
            assert fc.fc_parameters == live
            assert parameter_editor._config_step_processor.variables == original_variables
        fc.set_param.assert_not_called()
        assert plugin["if"]  # UI metadata removal must not mutate configuration JSON.

    def test_plane_step_11_offers_the_plane_servo_setup_to_every_plane(self, parameter_editor: ParameterEditor) -> None:
        """
        ArduPlane Step 11 offers the plane servo setup with or without QuadPlane enabled.

        GIVEN: The bundled ArduPlane Step 11 plugin and a plain plane with Q_ENABLE 0
        WHEN: Its availability is evaluated
        THEN: The plane servo setup is offered, because it also sets up plain planes
        """
        _ = self
        steps_file = Path(__file__).parent.parent / "ardupilot_methodic_configurator" / "configuration_steps_ArduPlane.json"
        step = json.loads(steps_file.read_text(encoding="utf-8"))["steps"]["11_servo_outputs.param"]
        parameter_editor._local_filesystem.get_plugin.return_value = step["plugin"]
        parameter_editor._local_filesystem.vehicle_type = "ArduPlane"
        parameter_editor._flight_controller.fc_parameters = {"Q_ENABLE": 0.0}

        assert parameter_editor.get_plugin("11_servo_outputs.param") == {
            "name": PLUGIN_PLANE_SERVO_SETUP,
            "placement": "left",
        }

    def test_unconditional_plugin_does_not_compound_saved_parameters(self, parameter_editor: ParameterEditor) -> None:
        """
        Unconditional plugins retain their inexpensive return path.

        GIVEN: A plugin without an if expression
        WHEN: Its metadata is requested
        THEN: No saved-parameter compounding is performed
        """
        _ = self
        parameter_editor._local_filesystem.get_plugin.return_value = {"name": PLUGIN_SERVO_OUT}
        parameter_editor._local_filesystem.compound_params.reset_mock()
        assert parameter_editor.get_plugin("custom.param") == {"name": PLUGIN_SERVO_OUT}
        parameter_editor._local_filesystem.compound_params.assert_not_called()

    def test_existing_rpm_plugin_keeps_its_json_condition(self, parameter_editor: ParameterEditor) -> None:
        """
        The additional contexts do not change existing component-based conditions.

        GIVEN: The bundled ArduPlane RPM plugin and changing ESC component types
        WHEN: Plugin availability is evaluated
        THEN: The existing expression still determines availability
        """
        _ = self
        steps_file = Path(__file__).parent.parent / "ardupilot_methodic_configurator" / "configuration_steps_ArduPlane.json"
        steps = json.loads(steps_file.read_text(encoding="utf-8"))["steps"]
        plugin = next(step["plugin"] for step in steps.values() if step.get("plugin", {}).get("name") == PLUGIN_ESC_RPM_SCALE)
        parameter_editor._local_filesystem.get_plugin.return_value = plugin
        for protocol, expected in [("None", False), ("Scripting", True)]:
            parameter_editor._config_step_processor.variables = {
                "vehicle_components": {"ESC": {"ESC->FC Telemetry": {"Protocol": protocol}}}
            }
            assert (parameter_editor.get_plugin("rpm.param") is not None) is expected

    def test_copter_servo_assistant_remains_available(self, parameter_editor: ParameterEditor) -> None:
        """ArduCopter's Step 11 plugin remains available without Q_ENABLE."""
        _ = self
        steps_file = Path(__file__).parent.parent / "ardupilot_methodic_configurator" / "configuration_steps_ArduCopter.json"
        step = json.loads(steps_file.read_text(encoding="utf-8"))["steps"]["11_servo_outputs.param"]
        parameter_editor._local_filesystem.get_plugin.return_value = step["plugin"]
        parameter_editor._local_filesystem.vehicle_type = "ArduCopter"
        parameter_editor._flight_controller.fc_parameters = {"FRAME_CLASS": 1.0}

        assert parameter_editor.get_plugin("11_servo_outputs.param") == {
            "name": PLUGIN_SERVO_OUT,
            "placement": "left",
        }

    @pytest.mark.parametrize(
        ("fc_parameters", "expected_plugin"),
        [
            ({"Q_ENABLE": 0.0, "Q_FRAME_CLASS": 1.0}, None),
            ({"Q_ENABLE": 1.0, "Q_FRAME_CLASS": 1.0}, {"name": PLUGIN_MOTOR_TEST, "placement": "left"}),
            ({"Q_ENABLE": 2.0, "Q_FRAME_CLASS": 1.0}, {"name": PLUGIN_MOTOR_TEST, "placement": "left"}),
            ({"Q_FRAME_CLASS": 1.0}, None),
            ({}, None),
        ],
        ids=["conventional-plane", "quadplane", "quadplane-vtol-auto", "unknown-enable", "unavailable-parameters"],
    )
    def test_plane_step_14_motor_test_follows_active_quadplane_configuration(
        self, parameter_editor: ParameterEditor, fc_parameters: dict[str, float], expected_plugin: dict | None
    ) -> None:
        """The real Step 14 plugin guard uses active Q_ENABLE, not the mere presence of Q frame parameters."""
        _ = self
        steps_file = Path(__file__).parent.parent / "ardupilot_methodic_configurator" / "configuration_steps_ArduPlane.json"
        step = json.loads(steps_file.read_text(encoding="utf-8"))["steps"]["14_esc.param"]
        parameter_editor._local_filesystem.get_plugin.return_value = step["plugin"]
        parameter_editor._flight_controller.fc_parameters = fc_parameters
        parameter_editor._config_step_processor.variables = {}

        with patch("ardupilot_methodic_configurator.data_model_parameter_editor.logging_warning") as mock_warning:
            assert parameter_editor.get_plugin("14_esc.param") == expected_plugin
        mock_warning.assert_not_called()
        parameter_editor._local_filesystem.get_plugin.assert_called_once_with("14_esc.param")
        assert parameter_editor._flight_controller.fc_parameters == fc_parameters

    def test_plane_step_14_plugin_tracks_current_fc_value_after_a_change(self, parameter_editor: ParameterEditor) -> None:
        """Rechecking the step after an FC change never retains a stale motor-test plugin."""
        _ = self
        steps_file = Path(__file__).parent.parent / "ardupilot_methodic_configurator" / "configuration_steps_ArduPlane.json"
        step = json.loads(steps_file.read_text(encoding="utf-8"))["steps"]["14_esc.param"]
        parameter_editor._local_filesystem.get_plugin.return_value = step["plugin"]
        parameter_editor._config_step_processor.variables = {}

        for enabled, expected in ((1.0, True), (0.0, False), (2.0, True), (0.0, False), (1.0, True)):
            parameter_editor._flight_controller.fc_parameters = {"Q_ENABLE": enabled, "Q_FRAME_CLASS": 1.0}
            assert (parameter_editor.get_plugin("14_esc.param") is not None) is expected

    def test_copter_step_14_motor_test_remains_available(self, parameter_editor: ParameterEditor) -> None:
        """The ArduCopter Step 14 motor-test registration remains unconditional."""
        _ = self
        steps_file = Path(__file__).parent.parent / "ardupilot_methodic_configurator" / "configuration_steps_ArduCopter.json"
        step = json.loads(steps_file.read_text(encoding="utf-8"))["steps"]["14_esc.param"]
        parameter_editor._local_filesystem.get_plugin.return_value = step["plugin"]
        parameter_editor._flight_controller.fc_parameters = {"FRAME_CLASS": 1.0}

        assert parameter_editor.get_plugin("14_esc.param") == {"name": PLUGIN_MOTOR_TEST, "placement": "left"}

    def test_user_sees_an_unconditional_plugin_for_the_step(self, parameter_editor: ParameterEditor) -> None:
        """
        A plugin without a condition is always offered.

        GIVEN: A step declaring a plugin with no if condition
        WHEN: The plugin for that step is requested
        THEN: The plugin is returned unchanged
        """
        plugin = {"name": PLUGIN_MOTOR_TEST}
        parameter_editor._local_filesystem.get_plugin.return_value = plugin

        assert parameter_editor.get_plugin("10_step.param") == plugin

    def test_user_sees_no_plugin_for_a_step_that_declares_none(self, parameter_editor: ParameterEditor) -> None:
        """
        No plugin is offered for a step that declares none.

        GIVEN: A step without a plugin
        WHEN: The plugin for that step is requested
        THEN: None is returned
        """
        parameter_editor._local_filesystem.get_plugin.return_value = None

        assert parameter_editor.get_plugin("10_step.param") is None

    def test_user_sees_a_conditional_plugin_only_when_its_condition_holds(self, parameter_editor: ParameterEditor) -> None:
        """
        A conditional plugin is offered when its condition evaluates to true.

        GIVEN: A step declaring a plugin guarded by an if condition that holds
        WHEN: The plugin for that step is requested
        THEN: The plugin is returned without leaking the condition to the frontend
        """
        parameter_editor._local_filesystem.get_plugin.return_value = {"name": PLUGIN_MOTOR_TEST, "if": "True"}
        parameter_editor._config_step_processor.variables = {"vehicle_components": {}}

        with patch(
            "ardupilot_methodic_configurator.data_model_parameter_editor.safe_evaluate", return_value=True
        ) as mock_eval:
            plugin = parameter_editor.get_plugin("10_step.param")

        assert plugin == {"name": PLUGIN_MOTOR_TEST}
        mock_eval.assert_called_once()
        variables = mock_eval.call_args.kwargs.get("variables")
        if variables is None and len(mock_eval.call_args.args) > 1:
            variables = mock_eval.call_args.args[1]
        assert variables is not None
        assert "fc_parameters" in variables

    def test_conditional_plugin_evaluation_includes_empty_fc_parameters(self, parameter_editor: ParameterEditor) -> None:
        """
        The plugin condition is evaluated with empty fc_parameters while the FC is disconnected.

        GIVEN: A conditional plugin and a flight controller reporting no parameters
        WHEN: The plugin for that step is requested
        THEN: The evaluation variables carry an empty fc_parameters dictionary
        """
        parameter_editor._local_filesystem.get_plugin.return_value = {"name": PLUGIN_MOTOR_TEST, "if": "True"}
        parameter_editor._config_step_processor.variables = {"vehicle_components": {}}
        parameter_editor._config_step_processor.variables["fc_parameters"] = {"Q_ENABLE": 1.0}
        parameter_editor._flight_controller.fc_parameters = {}

        with patch(
            "ardupilot_methodic_configurator.data_model_parameter_editor.safe_evaluate", return_value=True
        ) as mock_eval:
            parameter_editor.get_plugin("10_step.param")

        mock_eval.assert_called_once()
        variables = mock_eval.call_args.kwargs.get("variables")
        if variables is None and len(mock_eval.call_args.args) > 1:
            variables = mock_eval.call_args.args[1]
        assert variables is not None
        assert variables["fc_parameters"] == {}

    def test_user_sees_no_plugin_when_its_condition_does_not_hold(self, parameter_editor: ParameterEditor) -> None:
        """
        A conditional plugin is hidden when its condition evaluates to false.

        GIVEN: A step declaring a plugin guarded by an if condition that does not hold
        WHEN: The plugin for that step is requested
        THEN: None is returned
        """
        parameter_editor._local_filesystem.get_plugin.return_value = {"name": PLUGIN_MOTOR_TEST, "if": "False"}

        with patch("ardupilot_methodic_configurator.data_model_parameter_editor.safe_evaluate", return_value=False):
            assert parameter_editor.get_plugin("10_step.param") is None

    def test_user_sees_no_plugin_when_its_condition_cannot_be_evaluated(self, parameter_editor: ParameterEditor) -> None:
        """
        A plugin whose condition fails to evaluate is hidden instead of crashing the GUI.

        GIVEN: A step declaring a plugin whose if condition raises on evaluation
        WHEN: The plugin for that step is requested
        THEN: None is returned and no exception escapes
        """
        parameter_editor._local_filesystem.get_plugin.return_value = {"name": PLUGIN_MOTOR_TEST, "if": "bad expr"}

        with patch(
            "ardupilot_methodic_configurator.data_model_parameter_editor.safe_evaluate",
            side_effect=ConfigurationStepEvalError("boom"),
        ):
            assert parameter_editor.get_plugin("10_step.param") is None

    def test_user_gets_no_plugin_data_model_while_the_fc_is_disconnected(self, parameter_editor: ParameterEditor) -> None:
        """
        A plugin data model is not built while no flight controller is connected.

        GIVEN: A registered plugin and a disconnected flight controller
        WHEN: The plugin data model is requested
        THEN: None is returned
        """
        parameter_editor._flight_controller.master = None

        with patch("ardupilot_methodic_configurator.data_model_parameter_editor.plugin_factory") as mock_factory:
            mock_factory.is_registered.return_value = True
            assert parameter_editor.create_plugin_data_model(PLUGIN_MOTOR_TEST) is None
            mock_factory.create_model.assert_not_called()

    def test_system_rejects_an_unknown_plugin_name(self, parameter_editor: ParameterEditor) -> None:
        """
        Requesting a data model for an unregistered plugin is reported as a programming error.

        GIVEN: A plugin name that is not registered
        WHEN: The plugin data model is requested
        THEN: A ValueError naming the plugin is raised
        """
        with patch("ardupilot_methodic_configurator.data_model_parameter_editor.plugin_factory") as mock_factory:
            mock_factory.is_registered.return_value = False
            with pytest.raises(ValueError, match="not_a_plugin"):
                parameter_editor.create_plugin_data_model("not_a_plugin")


class TestLogAnalysisInputsSnapshot:
    """Test the defensive snapshot handed over to log analysis."""

    def test_log_analysis_cannot_mutate_the_live_project_data(self, parameter_editor: ParameterEditor) -> None:
        """
        Log analysis receives copies, so it cannot corrupt the live project state.

        GIVEN: Loaded vehicle components and configuration steps
        WHEN: The log analysis inputs are requested and then mutated
        THEN: The filesystem data is unchanged
        """
        components = {"Battery": {}}
        steps = {"10_step.param": {}}
        parameter_editor._local_filesystem.vehicle_components_fs.data = {"Components": components}
        parameter_editor._local_filesystem.configuration_steps = steps

        inputs = parameter_editor.get_log_analysis_context_inputs()
        inputs.vehicle_components["Battery"]["mutated"] = True
        inputs.configuration_steps["10_step.param"]["mutated"] = True

        assert components == {"Battery": {}}
        assert steps == {"10_step.param": {}}

    def test_caller_supplied_apm_doc_takes_precedence_over_the_project_one(self, parameter_editor: ParameterEditor) -> None:
        """
        An explicitly supplied APM document overrides the one loaded by the project.

        GIVEN: A project doc_dict and a caller supplied apm_doc
        WHEN: The log analysis inputs are requested with that apm_doc
        THEN: The caller supplied document is snapshotted
        """
        parameter_editor._local_filesystem.doc_dict = {"from": "project"}

        inputs = parameter_editor.get_log_analysis_context_inputs(apm_doc={"from": "caller"})

        assert inputs.apm_doc == {"from": "caller"}

    def test_log_analysis_gets_no_apm_doc_when_the_project_loaded_none(self, parameter_editor: ParameterEditor) -> None:
        """
        No APM document is reported when the project has not loaded one.

        GIVEN: An empty project doc_dict and no caller supplied document
        WHEN: The log analysis inputs are requested
        THEN: apm_doc is None
        """
        parameter_editor._local_filesystem.doc_dict = {}

        assert parameter_editor.get_log_analysis_context_inputs().apm_doc is None


class TestFileExplorerIntegration:
    """Test the OS specific file explorer invocation used after writing summary files."""

    def test_windows_users_get_the_written_file_preselected(self) -> None:
        """
        On Windows the explorer is asked to select the written file.

        GIVEN: A Windows host
        WHEN: The file explorer is opened on a written file
        THEN: explorer is invoked with the select flag
        """
        with (
            patch("ardupilot_methodic_configurator.data_model_parameter_editor.platform.system", return_value="Windows"),
            patch("ardupilot_methodic_configurator.data_model_parameter_editor.subprocess.run") as mock_run,
        ):
            ParameterEditor._open_file_explorer_and_select(Path("summary.zip"))

        mock_run.assert_called_once()
        command = mock_run.call_args.args[0] if mock_run.call_args.args else mock_run.call_args.kwargs["args"]
        assert command[0] == "explorer"

    def test_macos_users_get_the_written_file_revealed_in_finder(self) -> None:
        """
        On macOS the file is revealed in Finder.

        GIVEN: A macOS host
        WHEN: The file explorer is opened on a written file
        THEN: open is invoked with the reveal flag
        """
        with (
            patch("ardupilot_methodic_configurator.data_model_parameter_editor.platform.system", return_value="Darwin"),
            patch("ardupilot_methodic_configurator.data_model_parameter_editor.subprocess.run") as mock_run,
        ):
            ParameterEditor._open_file_explorer_and_select(Path("summary.zip"))

        mock_run.assert_called_once()
        command = mock_run.call_args.args[0] if mock_run.call_args.args else mock_run.call_args.kwargs["args"]
        assert command[:2] == ["open", "-R"]

    def test_linux_users_get_the_first_available_file_manager(self) -> None:
        """
        On Linux the first file manager that starts is used.

        GIVEN: A Linux host where nautilus is available
        WHEN: The file explorer is opened on a written file
        THEN: nautilus is invoked and no further file manager is tried
        """
        with (
            patch("ardupilot_methodic_configurator.data_model_parameter_editor.platform.system", return_value="Linux"),
            patch("ardupilot_methodic_configurator.data_model_parameter_editor.subprocess.run") as mock_run,
        ):
            ParameterEditor._open_file_explorer_and_select(Path("summary.zip"))

        mock_run.assert_called_once()
        command = mock_run.call_args.args[0] if mock_run.call_args.args else mock_run.call_args.kwargs["args"]
        assert command[0] == "nautilus"

    def test_linux_users_fall_back_to_opening_the_parent_directory(self) -> None:
        """
        On a Linux host without any known file manager the parent directory is opened.

        GIVEN: A Linux host where every file manager is missing
        WHEN: The file explorer is opened on a written file
        THEN: xdg-open is used on the parent directory
        """
        attempts: list[list[str]] = []

        def run_side_effect(cmd, **_kwargs) -> None:
            attempts.append(cmd)
            if cmd[0] != "xdg-open":
                raise FileNotFoundError(cmd[0])

        with (
            patch("ardupilot_methodic_configurator.data_model_parameter_editor.platform.system", return_value="Linux"),
            patch(
                "ardupilot_methodic_configurator.data_model_parameter_editor.subprocess.run",
                side_effect=run_side_effect,
            ),
        ):
            ParameterEditor._open_file_explorer_and_select(Path("dir/summary.zip"))

        assert attempts[-1][0] == "xdg-open"

    def test_a_failing_file_explorer_never_breaks_the_summary_workflow(self) -> None:
        """
        A file explorer failure is logged instead of propagating to the caller.

        GIVEN: A host where launching the file explorer raises an OSError
        WHEN: The file explorer is opened on a written file
        THEN: No exception escapes
        """
        with (
            patch("ardupilot_methodic_configurator.data_model_parameter_editor.platform.system", return_value="Darwin"),
            patch(
                "ardupilot_methodic_configurator.data_model_parameter_editor.subprocess.run",
                side_effect=OSError("no explorer"),
            ),
        ):
            ParameterEditor._open_file_explorer_and_select(Path("summary.zip"))


class TestForumHelpZipWorkflow:
    """Test the creation of the support zip that users upload to the ArduPilot forum."""

    def test_user_gets_a_timestamped_zip_revealed_in_the_file_manager(self, parameter_editor: ParameterEditor) -> None:
        """
        A support zip is created, revealed in the file manager and the forum is opened.

        GIVEN: A vehicle project with at least one intermediate parameter file
        WHEN: The user creates the forum help zip
        THEN: The zip is created without apm.pdef.xml, revealed to the user and the forum is opened
        AND: The workflow reports success
        """
        parameter_editor._local_filesystem.vehicle_dir = "/vehicles/MyQuad"
        parameter_editor._local_filesystem.zip_files.return_value = "/vehicles/MyQuad/MyQuad.zip"
        show_info = MagicMock()

        with (
            patch.object(ParameterEditor, "_open_file_explorer_and_select") as mock_reveal,
            patch("ardupilot_methodic_configurator.data_model_parameter_editor.webbrowser_open_url") as mock_browser,
        ):
            result = parameter_editor.create_forum_help_zip_workflow(show_info, MagicMock())

        assert result is True
        assert parameter_editor._local_filesystem.zip_files.call_args.kwargs["include_apm_pdef"] is False
        assert parameter_editor._local_filesystem.zip_files.call_args.kwargs["zip_file_name"].startswith("MyQuad_")
        mock_reveal.assert_called_once()
        mock_browser.assert_called_once_with("https://discuss.ardupilot.org")
        assert "/vehicles/MyQuad/MyQuad.zip" in show_info.call_args[0][1]

    def test_user_is_told_when_the_project_has_no_parameter_file_to_zip(self, parameter_editor: ParameterEditor) -> None:
        """
        The user is told the project is empty instead of receiving a useless zip.

        GIVEN: A vehicle project without intermediate parameter files
        WHEN: The user creates the forum help zip
        THEN: An error is shown, no zip is written and the workflow reports failure
        """
        parameter_editor._local_filesystem.vehicle_dir = "/vehicles/MyQuad"
        parameter_editor._local_filesystem.file_parameters = {}
        show_error = MagicMock()

        result = parameter_editor.create_forum_help_zip_workflow(MagicMock(), show_error)

        assert result is False
        parameter_editor._local_filesystem.zip_files.assert_not_called()
        show_error.assert_called_once()

    def test_user_is_told_when_the_zip_cannot_be_written_to_disk(self, parameter_editor: ParameterEditor) -> None:
        """
        A filesystem failure while writing the zip is reported instead of crashing the GUI.

        GIVEN: A vehicle directory the user cannot write to
        WHEN: The user creates the forum help zip
        THEN: An error is shown and the workflow reports failure
        """
        parameter_editor._local_filesystem.vehicle_dir = "/vehicles/MyQuad"
        parameter_editor._local_filesystem.zip_files.side_effect = PermissionError("read-only volume")
        show_error = MagicMock()

        result = parameter_editor.create_forum_help_zip_workflow(MagicMock(), show_error)

        assert result is False
        show_error.assert_called_once()


class TestParameterAdditionRules:
    """Test the rules that decide whether a parameter can be added to the current file."""

    def test_user_cannot_add_a_parameter_without_a_name(self, parameter_editor: ParameterEditor) -> None:
        """
        An empty parameter name is rejected.

        GIVEN: A user who confirms the add dialog without typing a name
        WHEN: The parameter is added
        THEN: An InvalidParameterNameError is raised
        """
        with pytest.raises(InvalidParameterNameError):
            parameter_editor.add_parameter_to_current_file("")

    def test_user_cannot_add_a_parameter_that_is_already_in_the_file(self, parameter_editor: ParameterEditor) -> None:
        """
        A parameter already present in the file is rejected with an edit-instead hint.

        GIVEN: A parameter that exists in the current file and was not deleted
        WHEN: The user tries to add it again
        THEN: An InvalidParameterNameError is raised
        """
        parameter_editor.current_file = "test_file.param"
        parameter_editor._local_filesystem.file_parameters = {"test_file.param": ParDict({"PARAM1": Par(1.0)})}

        with pytest.raises(InvalidParameterNameError):
            parameter_editor.add_parameter_to_current_file("PARAM1")

    def test_user_cannot_add_an_unknown_parameter_while_documentation_is_loaded(
        self, parameter_editor: ParameterEditor
    ) -> None:
        """
        A parameter absent from apm.pdef.xml is rejected while documentation is available.

        GIVEN: A loaded apm.pdef.xml without the requested parameter and no FC parameters
        WHEN: The user tries to add it
        THEN: An InvalidParameterNameError naming the file is raised
        """
        parameter_editor.current_file = "test_file.param"
        parameter_editor._local_filesystem.file_parameters = {"test_file.param": ParDict()}
        parameter_editor._local_filesystem.doc_dict = {"KNOWN_PARAM": {}}
        parameter_editor._flight_controller.fc_parameters = {}

        with pytest.raises(InvalidParameterNameError, match=r"apm\.pdef\.xml"):
            parameter_editor.add_parameter_to_current_file("UNKNOWN_PARAM")

    def test_user_cannot_add_any_parameter_without_documentation_and_without_an_fc(
        self, parameter_editor: ParameterEditor
    ) -> None:
        """
        Adding is impossible when neither apm.pdef.xml nor a connected FC can validate the name.

        GIVEN: No apm.pdef.xml and no FC parameters
        WHEN: The user tries to add a parameter
        THEN: An OperationNotPossibleError is raised
        """
        parameter_editor.current_file = "test_file.param"
        parameter_editor._local_filesystem.file_parameters = {"test_file.param": ParDict()}
        parameter_editor._local_filesystem.doc_dict = {}
        parameter_editor._flight_controller.fc_parameters = {}

        with pytest.raises(OperationNotPossibleError):
            parameter_editor.add_parameter_to_current_file("ANY_PARAM")

    def test_user_cannot_autocomplete_parameter_names_without_documentation_or_an_fc(
        self, parameter_editor: ParameterEditor
    ) -> None:
        """
        Autocompletion is refused when there is no source of parameter names.

        GIVEN: No apm.pdef.xml and no FC parameters
        WHEN: The list of addable parameter names is requested
        THEN: An OperationNotPossibleError is raised
        """
        parameter_editor._local_filesystem.doc_dict = {}
        parameter_editor._flight_controller.fc_parameters = {}

        with pytest.raises(OperationNotPossibleError):
            parameter_editor.get_possible_add_param_names()


class TestBulkAddFeedback:
    """Test the feedback shown to the user after adding several parameters at once."""

    def test_user_sees_a_success_message_when_every_parameter_is_added(self) -> None:
        """
        A plain success is reported when nothing was skipped or rejected.

        GIVEN: Two parameters added and none skipped or failed
        WHEN: The bulk feedback message is generated
        THEN: The message type is success
        """
        kind, _title, message = ParameterEditor.generate_bulk_add_feedback_message(["A", "B"], [], [])

        assert kind == "success"
        assert "2" in message

    def test_user_sees_a_partial_success_listing_skipped_and_failed_names(self) -> None:
        """
        A partial success lists what was skipped and what failed.

        GIVEN: One parameter added, one skipped and one failed
        WHEN: The bulk feedback message is generated
        THEN: The message type is warning and both names appear
        """
        kind, _title, message = ParameterEditor.generate_bulk_add_feedback_message(["A"], ["B"], ["C"])

        assert kind == "warning"
        assert "B" in message
        assert "C" in message

    def test_user_is_told_nothing_changed_when_every_parameter_already_exists(self) -> None:
        """
        Adding only already-present parameters reports a no-op.

        GIVEN: Two skipped parameters and nothing added or failed
        WHEN: The bulk feedback message is generated
        THEN: The message type is info
        """
        kind, _title, _message = ParameterEditor.generate_bulk_add_feedback_message([], ["A", "B"], [])

        assert kind == "info"

    def test_user_sees_an_error_when_every_parameter_is_rejected(self) -> None:
        """
        Adding only invalid parameters is reported as an error.

        GIVEN: Two failed parameters and nothing added or skipped
        WHEN: The bulk feedback message is generated
        THEN: The message type is error and both names appear
        """
        kind, _title, message = ParameterEditor.generate_bulk_add_feedback_message([], [], ["A", "B"])

        assert kind == "error"
        assert "A" in message

    def test_user_sees_an_error_when_parameters_were_only_skipped_and_rejected(self) -> None:
        """
        A mix of skipped and failed with nothing added is reported as an error.

        GIVEN: One skipped and one failed parameter, none added
        WHEN: The bulk feedback message is generated
        THEN: The message type is error and both names appear
        """
        kind, _title, message = ParameterEditor.generate_bulk_add_feedback_message([], ["A"], ["B"])

        assert kind == "error"
        assert "A" in message
        assert "B" in message

    def test_system_reports_an_error_for_an_empty_bulk_add_result(self) -> None:
        """
        An empty result set is reported as an error rather than silently succeeding.

        GIVEN: No added, skipped or failed parameters
        WHEN: The bulk feedback message is generated
        THEN: The message type is error
        """
        kind, _title, _message = ParameterEditor.generate_bulk_add_feedback_message([], [], [])

        assert kind == "error"


class TestUnsavedComponentChangesPrompt:
    """Test how unsaved component-data edits are handled when writing changes."""

    def test_recent_save_prompt_suppresses_a_second_prompt_during_handoff(self, parameter_editor: ParameterEditor) -> None:
        """A save prompt shown moments earlier is not repeated during the window handoff."""
        parameter_editor._last_time_asked_to_save = 100.0
        ask = MagicMock()

        with (
            patch.object(parameter_editor, "_has_unsaved_changes", return_value=True),
            patch.object(parameter_editor, "_export_current_file") as mock_export,
            patch("ardupilot_methodic_configurator.data_model_parameter_editor.time", return_value=100.5),
        ):
            result = parameter_editor.handle_write_changes_workflow(
                annotate_params_into_files=False,
                ask_user_confirmation=ask,
            )

        assert result is False
        ask.assert_not_called()
        mock_export.assert_not_called()

    def test_user_saving_parameters_also_saves_pending_component_edits(self, parameter_editor: ParameterEditor) -> None:
        """
        Confirming the save prompt writes both the parameter file and the component data.

        GIVEN: Edited parameters and edited component data
        WHEN: The user confirms the save prompt
        THEN: The parameter file is exported and the component data is saved without a second prompt
        """
        parameter_editor._local_filesystem.vehicle_components_fs.has_unsaved_changes.return_value = True
        ask = MagicMock(return_value=True)

        with (
            patch.object(parameter_editor, "_has_unsaved_changes", return_value=True),
            patch.object(parameter_editor, "_export_current_file") as mock_export,
            patch.object(parameter_editor, "save_vehicle_components") as mock_save,
        ):
            result = parameter_editor.handle_write_changes_workflow(
                annotate_params_into_files=False, ask_user_confirmation=ask
            )

        assert result is True
        mock_export.assert_called_once()
        mock_save.assert_called_once()
        assert ask.call_count == 1

    def test_user_declining_parameter_save_is_asked_separately_about_components(
        self, parameter_editor: ParameterEditor
    ) -> None:
        """
        Declining the parameter save still offers to keep the component edits.

        GIVEN: Edited parameters and edited component data
        WHEN: The user declines the parameter save but accepts the component save
        THEN: No parameter file is exported and the component data is saved
        """
        parameter_editor._local_filesystem.vehicle_components_fs.has_unsaved_changes.return_value = True
        ask = MagicMock(side_effect=[False, True])

        with (
            patch.object(parameter_editor, "_has_unsaved_changes", return_value=True),
            patch.object(parameter_editor, "_export_current_file") as mock_export,
            patch.object(parameter_editor, "save_vehicle_components") as mock_save,
        ):
            result = parameter_editor.handle_write_changes_workflow(
                annotate_params_into_files=False, ask_user_confirmation=ask
            )

        assert result is False
        mock_export.assert_not_called()
        mock_save.assert_called_once()

    def test_user_declining_both_prompts_reverts_the_component_edits(self, parameter_editor: ParameterEditor) -> None:
        """
        Declining both prompts discards the component edits instead of leaving them in memory.

        GIVEN: Edited parameters and edited component data
        WHEN: The user declines both the parameter save and the component save
        THEN: The component data is reverted and nothing is written
        """
        parameter_editor._local_filesystem.vehicle_components_fs.has_unsaved_changes.return_value = True
        ask = MagicMock(side_effect=[False, False])

        with (
            patch.object(parameter_editor, "_has_unsaved_changes", return_value=True),
            patch.object(parameter_editor, "save_vehicle_components") as mock_save,
            patch.object(parameter_editor, "revert_vehicle_components") as mock_revert,
        ):
            parameter_editor.handle_write_changes_workflow(annotate_params_into_files=False, ask_user_confirmation=ask)

        mock_save.assert_not_called()
        mock_revert.assert_called_once()

    def test_user_with_only_component_edits_is_prompted_about_them(self, parameter_editor: ParameterEditor) -> None:
        """
        Component-only edits still trigger a save prompt.

        GIVEN: Unchanged parameters but edited component data
        WHEN: The user confirms the prompt
        THEN: The component data is saved and no parameter file is exported
        """
        parameter_editor._local_filesystem.vehicle_components_fs.has_unsaved_changes.return_value = True
        parameter_editor._last_time_asked_to_save = 0.0
        ask = MagicMock(return_value=True)

        with (
            patch.object(parameter_editor, "_has_unsaved_changes", return_value=False),
            patch.object(parameter_editor, "_export_current_file") as mock_export,
            patch.object(parameter_editor, "save_vehicle_components") as mock_save,
        ):
            result = parameter_editor.handle_write_changes_workflow(
                annotate_params_into_files=False, ask_user_confirmation=ask
            )

        assert result is True
        mock_export.assert_not_called()
        mock_save.assert_called_once()

    def test_user_with_component_edits_can_discard_them(self, parameter_editor: ParameterEditor) -> None:
        """
        Declining the component-only prompt reverts the edits.

        GIVEN: Unchanged parameters but edited component data
        WHEN: The user declines the prompt
        THEN: The component data is reverted
        """
        parameter_editor._local_filesystem.vehicle_components_fs.has_unsaved_changes.return_value = True
        parameter_editor._last_time_asked_to_save = 0.0
        ask = MagicMock(return_value=False)

        with (
            patch.object(parameter_editor, "_has_unsaved_changes", return_value=False),
            patch.object(parameter_editor, "revert_vehicle_components") as mock_revert,
        ):
            result = parameter_editor.handle_write_changes_workflow(
                annotate_params_into_files=False, ask_user_confirmation=ask
            )

        assert result is False
        mock_revert.assert_called_once()


class TestManualOverridePersistenceAcrossNavigation:  # pylint: disable=too-few-public-methods
    """Protect persisted manual override values during configuration-step rebuilds."""

    def test_repopulate_does_not_reapply_derived_value_to_manual_override(self, parameter_editor: ParameterEditor) -> None:
        """A saved derived override must win over the newly computed derived value."""
        parameter_editor.current_file = "test_file.param"
        manual_param = ArduPilotParameter(
            "PARAM1",
            Par(42.0, "@manual_override user value"),
            derived_par=Par(99.0, "derived by configuration"),
        )
        derived_params = ParDict({"PARAM1": Par(99.0, "derived by configuration")})
        parameter_editor._config_step_processor.process_configuration_step = MagicMock(
            return_value=(
                {"PARAM1": manual_param},
                [],
                [],
                set(),
                [],
                derived_params,
                set(),
            )
        )

        parameter_editor._repopulate_configuration_step_parameters()

        reloaded_param = parameter_editor.current_step_parameters["PARAM1"]
        assert reloaded_param.is_manual_override
        assert reloaded_param.get_new_value() == 42.0
        assert reloaded_param.change_reason == "user value"


class TestCopyFlightControllerValuesEdgeCases:
    """Test how out-of-range and unchanged flight controller values are copied into a file."""

    def test_user_keeps_an_out_of_range_value_that_came_from_the_flight_controller(
        self, parameter_editor: ParameterEditor
    ) -> None:
        """
        A value the flight controller reports is accepted even when it is outside the documented range.

        GIVEN: A parameter whose FC value is out of the documented range
        WHEN: The FC values are copied into the current file
        THEN: The copy is reported as having changed something
        """
        param = MagicMock()
        param.set_new_value.side_effect = ParameterOutOfRangeError("out of range")
        parameter_editor.current_step_parameters = {"PARAM1": param}

        assert parameter_editor._update_parameters_from_fc_values({"PARAM1": 999.0}) == FcParameterCopyResult(copied=1)
        param.set_new_value.assert_called_once_with("999.0", ignore_out_of_range=True)

    def test_user_sees_no_change_when_the_flight_controller_values_already_match(
        self, parameter_editor: ParameterEditor
    ) -> None:
        """
        Copying values identical to the ones already in the file changes nothing.

        GIVEN: A parameter whose FC value equals the file value
        WHEN: The FC values are copied into the current file
        THEN: No change is reported
        """
        param = MagicMock()
        param.set_new_value.side_effect = ParameterUnchangedError("unchanged")
        parameter_editor.current_step_parameters = {"PARAM1": param}

        assert parameter_editor._update_parameters_from_fc_values({"PARAM1": 1.0}) == FcParameterCopyResult(unchanged=1)

    def test_system_skips_a_flight_controller_value_that_cannot_be_converted(self, parameter_editor: ParameterEditor) -> None:
        """
        A value that cannot be converted is skipped instead of aborting the whole copy.

        GIVEN: One parameter that raises on conversion and one that accepts the value
        WHEN: The FC values are copied into the current file
        THEN: The valid parameter is still updated and a change is reported
        """
        bad = MagicMock()
        bad.set_new_value.side_effect = ValueError("not a number")
        good = ArduPilotParameter("GOOD", Par(1.0))
        parameter_editor.current_step_parameters = {"BAD": bad, "GOOD": good}

        with patch("ardupilot_methodic_configurator.data_model_parameter_editor.logging_exception") as mock_exception:
            result = parameter_editor._update_parameters_from_fc_values({"BAD": 1.0, "GOOD": 2.0})

        assert good.get_new_value() == 2.0
        assert result == FcParameterCopyResult(copied=1, failed=1)
        mock_exception.assert_called_once_with("Failed to update in-memory value for BAD after FC copy")

    def test_system_warns_without_a_traceback_when_a_parameter_is_forced_or_derived(
        self, parameter_editor: ParameterEditor
    ) -> None:
        """
        A forced or derived parameter cannot be replaced by a value from the flight controller.

        GIVEN: A parameter that rejects an FC value because it is forced or derived
        WHEN: The FC value is copied into the current file
        THEN: Its error message is logged as a warning without an exception traceback
        """
        param = MagicMock()
        error_message = "This parameter is forced or derived and cannot be changed."
        error = ParameterForcedOrDerivedError(error_message)
        param.set_new_value.side_effect = error
        parameter_editor.current_step_parameters = {"FORCED": param}

        with patch("ardupilot_methodic_configurator.data_model_parameter_editor.logging_warning") as mock_warning:
            result = parameter_editor._update_parameters_from_fc_values({"FORCED": 1.0})

        assert result == FcParameterCopyResult(failed=1)
        mock_warning.assert_called_once_with(
            "Parameter FORCED could not be updated because it is forced or derived: "
            "This parameter is forced or derived and cannot be changed."
        )

    def test_system_skips_a_flight_controller_value_absent_from_the_current_step(
        self, parameter_editor: ParameterEditor
    ) -> None:
        """
        A flight controller parameter that is not part of the current step is ignored.

        GIVEN: An FC value whose parameter is not in the current step
        WHEN: The FC values are copied into the current file
        THEN: No change is reported
        """
        parameter_editor.current_step_parameters = {}

        assert parameter_editor._update_parameters_from_fc_values({"ABSENT": 1.0}) == FcParameterCopyResult(failed=1)


class TestFlightControllerParameterDiffExport:
    """Test the export of flight controller parameters that differ from the project files."""

    def test_user_gets_a_diff_file_named_after_the_processed_step_range(self, parameter_editor: ParameterEditor) -> None:
        """
        The exported diff file name carries the range of configuration steps it covers.

        GIVEN: FC parameters that are absent from the project files
        WHEN: The diff export runs for a range of steps
        THEN: A file named after the first and last step is exported
        """
        parameter_editor._local_filesystem.file_parameters = {"01_first.param": ParDict({"PARAM1": Par(1.0)})}
        fc_params = ParDict({"EXTRA_PARAM": Par(7.0)})

        parameter_editor._export_fc_params_missing_or_different_in_amc_files(fc_params, "01_first.param")

        exported_name = parameter_editor._local_filesystem.export_to_param.call_args[0][1]
        assert exported_name.endswith("01_first_to_01_first.param")

    def test_boot_calibration_parameters_are_never_exported_as_a_difference(self, parameter_editor: ParameterEditor) -> None:
        """
        Parameters recalibrated at every boot are excluded from the diff export.

        GIVEN: FC parameters containing only boot calibration offsets
        WHEN: The diff export runs
        THEN: Nothing is exported
        """
        parameter_editor._local_filesystem.file_parameters = {"01_first.param": ParDict()}
        fc_params = ParDict({"INS_ACCOFFS_X": Par(0.1), "INS_GYROFFS_Z": Par(0.2)})

        parameter_editor._export_fc_params_missing_or_different_in_amc_files(fc_params, "01_first.param")

        parameter_editor._local_filesystem.export_to_param.assert_not_called()

    def test_diff_export_covers_both_the_current_step_and_the_whole_project(self, parameter_editor: ParameterEditor) -> None:
        """
        The diff is exported twice, once up to the current step and once for the full project.

        GIVEN: A project with several configuration steps
        WHEN: The diff export runs
        THEN: The per-file export is invoked for the current file and for the last file
        """
        parameter_editor.current_file = "01_first.param"
        parameter_editor._local_filesystem.file_parameters = {
            "01_first.param": ParDict(),
            "24_last.param": ParDict(),
        }

        with (
            patch.object(parameter_editor, "_get_non_default_non_read_only_fc_params", return_value=ParDict()),
            patch.object(parameter_editor, "_export_fc_params_missing_or_different_in_amc_files") as mock_export,
        ):
            parameter_editor._export_fc_params_missing_or_different()

        assert [call[0][1] for call in mock_export.call_args_list] == ["01_first.param", "24_last.param"]


class TestExportUpToCurrentStep:
    """Test the single-range FC difference export used by the Ctrl-E shortcut."""

    def test_export_up_to_current_step_names_the_file_after_the_current_step(self, parameter_editor: ParameterEditor) -> None:
        """
        The output range ends at the current step.

        GIVEN: FC parameters that differ from the AMC files and a current step
        WHEN: The export up to the current step runs
        THEN: Only one file ending at the current step is written and its name is returned
        """
        parameter_editor.current_file = "02_second.param"
        parameter_editor._flight_controller.fc_parameters = {"TEST": 2.0}
        parameter_editor._local_filesystem.file_parameters = {"01_first.param": ParDict(), "02_second.param": ParDict()}
        parameter_editor._local_filesystem.compound_params.return_value = (ParDict(), "01_first.param")
        fc_params = ParDict({"TEST": Par(2.0, "")})

        with patch.object(parameter_editor, "_get_non_default_non_read_only_fc_params", return_value=fc_params):
            filename = parameter_editor.export_fc_params_missing_or_different_up_to_current_step()

        expected = "fc_params_missing_or_different_in_the_amc_param_files_01_first_to_02_second.param"
        assert filename == expected
        parameter_editor._local_filesystem.export_to_param.assert_called_once()
        assert parameter_editor._local_filesystem.export_to_param.call_args.args[1] == expected

    def test_has_fc_parameters_reflects_the_flight_controller_state(self, parameter_editor: ParameterEditor) -> None:
        """
        Availability follows the downloaded FC parameters.

        GIVEN: A flight controller with and without parameters
        WHEN: The availability is queried
        THEN: It is True only when parameters exist
        """
        parameter_editor._flight_controller.fc_parameters = {}
        assert parameter_editor.has_fc_parameters is False
        parameter_editor._flight_controller.fc_parameters = {"TEST": 1.0}
        assert parameter_editor.has_fc_parameters is True


class TestOptionalStepDetection:
    """Test how optional configuration steps are detected from their mandatory percentage."""

    def test_optional_step_detection_defaults_to_the_current_file(self, parameter_editor: ParameterEditor) -> None:
        """
        Omitting the file name checks the file currently open.

        GIVEN: A current file documented as mostly optional
        WHEN: The optional check runs without a file name
        THEN: The current file is the one queried
        """
        parameter_editor.current_file = "optional_step.param"

        assert parameter_editor.is_configuration_step_optional() is True

    def test_a_step_with_unparsable_documentation_is_treated_as_optional(self, parameter_editor: ParameterEditor) -> None:
        """
        A step whose mandatory text cannot be parsed is treated as optional rather than blocking.

        GIVEN: A step whose mandatory documentation is not a percentage
        WHEN: The optional check runs
        THEN: The step is reported as optional
        """
        parameter_editor._local_filesystem.get_documentation_text_and_url.side_effect = None
        parameter_editor._local_filesystem.get_documentation_text_and_url.return_value = ("not a percentage", "")

        assert parameter_editor.is_configuration_step_optional("10_step.param") is True

    def test_navigation_stops_when_the_current_file_is_unknown(self, parameter_editor: ParameterEditor) -> None:
        """
        Navigation returns nothing when the current file is not part of the project.

        GIVEN: A current file that is absent from the project files
        WHEN: The next non-optional file is requested
        THEN: None is returned
        """
        parameter_editor.current_file = "not_in_project.param"
        parameter_editor._local_filesystem.file_parameters = {"01_first.param": ParDict()}

        assert parameter_editor.get_next_non_optional_file() is None

    def test_navigation_returns_nothing_for_an_empty_project(self, parameter_editor: ParameterEditor) -> None:
        """
        Navigation returns nothing when the project holds no parameter file.

        GIVEN: A project without parameter files
        WHEN: The previous non-optional file is requested
        THEN: None is returned
        """
        parameter_editor._local_filesystem.file_parameters = {}

        assert parameter_editor.get_previous_non_optional_file() is None


class TestConfigurationStepParameterRepopulation:
    """Test the add and delete operations applied when a configuration step is loaded."""

    def test_step_declared_parameters_are_added_to_the_current_step(self, parameter_editor: ParameterEditor) -> None:
        """
        Parameters declared by the configuration step are added when they are missing.

        GIVEN: A step declaring an add_parameters entry absent from the file
        WHEN: The configuration step is repopulated
        THEN: The parameter is present and tracked as added
        """
        step_file = "10_step.param"
        parameter_editor.current_file = step_file
        parameter_editor._local_filesystem.configuration_steps = {step_file: {"why": "add a parameter"}}
        parameter_editor._local_filesystem.forced_parameters = {}
        parameter_editor._local_filesystem.add_parameters = {step_file: ParDict({"NEW_PARAM": Par(3.0)})}
        parameter_editor._local_filesystem.compute_deletions.return_value = set()

        with patch.object(
            parameter_editor._config_step_processor,
            "process_configuration_step",
            return_value=({}, [], [], [], [], {}, set()),
        ):
            parameter_editor._repopulate_configuration_step_parameters()

        assert "NEW_PARAM" in parameter_editor.current_step_parameters
        assert "NEW_PARAM" in parameter_editor._added_parameters

    def test_step_declared_deletions_remove_parameters_from_the_current_step(self, parameter_editor: ParameterEditor) -> None:
        """
        Parameters the step marks for deletion are removed and tracked.

        GIVEN: A step whose delete rules target an existing parameter
        WHEN: The configuration step is repopulated
        THEN: The parameter is gone and tracked as deleted
        """
        step_file = "10_step.param"
        parameter_editor.current_file = step_file
        parameter_editor._local_filesystem.configuration_steps = {step_file: {"why": "delete a parameter"}}
        parameter_editor._local_filesystem.forced_parameters = {}
        parameter_editor._local_filesystem.add_parameters = {}
        parameter_editor._local_filesystem.compute_deletions.return_value = {"OLD_PARAM"}

        with patch.object(
            parameter_editor._config_step_processor,
            "process_configuration_step",
            return_value=({"OLD_PARAM": MagicMock()}, [], [], [], [], {}, set()),
        ):
            parameter_editor._repopulate_configuration_step_parameters()

        assert "OLD_PARAM" not in parameter_editor.current_step_parameters
        assert "OLD_PARAM" in parameter_editor._deleted_parameters


class TestSummaryZipOverwrite:
    """Test the overwrite prompt shown before writing the summary zip file."""

    def test_user_is_asked_before_an_existing_summary_zip_is_overwritten(self, parameter_editor: ParameterEditor) -> None:
        """
        An existing summary zip is only replaced after the user confirms.

        GIVEN: A summary zip that already exists on disk
        WHEN: The user confirms the overwrite
        THEN: The zip is written and the user is told where it is
        """
        parameter_editor._local_filesystem.zip_file_exists.return_value = True
        parameter_editor._local_filesystem.zip_file_path.return_value = "/vehicles/MyQuad/summary.zip"
        show_info = MagicMock()

        result = parameter_editor._write_zip_file_workflow([], show_info, MagicMock(return_value=True))

        assert result is True
        parameter_editor._local_filesystem.zip_files.assert_called_once()
        assert "/vehicles/MyQuad/summary.zip" in show_info.call_args[0][1]

    def test_user_can_keep_the_existing_summary_zip(self, parameter_editor: ParameterEditor) -> None:
        """
        Declining the overwrite prompt leaves the existing zip untouched.

        GIVEN: A summary zip that already exists on disk
        WHEN: The user declines the overwrite
        THEN: No zip is written and no message is shown
        """
        parameter_editor._local_filesystem.zip_file_exists.return_value = True
        show_info = MagicMock()

        result = parameter_editor._write_zip_file_workflow([], show_info, MagicMock(return_value=False))

        assert result is False
        parameter_editor._local_filesystem.zip_files.assert_not_called()
        show_info.assert_not_called()

    def test_a_new_summary_zip_is_written_without_asking(self, parameter_editor: ParameterEditor) -> None:
        """
        No prompt is shown when the summary zip does not exist yet.

        GIVEN: No existing summary zip
        WHEN: The summary zip is written
        THEN: The zip is written and the user is not asked anything
        """
        parameter_editor._local_filesystem.zip_file_exists.return_value = False
        ask_confirmation = MagicMock()

        result = parameter_editor._write_zip_file_workflow([], MagicMock(), ask_confirmation)

        assert result is True
        ask_confirmation.assert_not_called()
        parameter_editor._local_filesystem.zip_files.assert_called_once()


class TestProjectAccessors:
    """Test the read-only project accessors exposed to the GUI layer."""

    def test_gui_reads_the_vehicle_directory_from_the_project(self, parameter_editor: ParameterEditor) -> None:
        """
        The vehicle directory comes from the loaded project.

        GIVEN: A project loaded from a vehicle directory
        WHEN: The vehicle directory is requested
        THEN: The project directory is returned
        """
        parameter_editor._local_filesystem.vehicle_dir = "/vehicles/MyQuad"

        assert parameter_editor.get_vehicle_directory() == "/vehicles/MyQuad"

    def test_gui_lists_the_project_parameter_files_in_order(self, parameter_editor: ParameterEditor) -> None:
        """
        The parameter file list mirrors the project files.

        GIVEN: A project with two parameter files
        WHEN: The parameter file list is requested
        THEN: Both file names are returned in project order
        """
        parameter_editor._local_filesystem.file_parameters = {"01_first.param": {}, "02_second.param": {}}

        assert parameter_editor.parameter_files() == ["01_first.param", "02_second.param"]

    def test_gui_knows_whether_parameter_documentation_is_available(self, parameter_editor: ParameterEditor) -> None:
        """
        Documentation availability follows whether apm.pdef.xml was loaded.

        GIVEN: A project with and then without loaded documentation
        WHEN: Documentation availability is requested
        THEN: The answer follows the loaded documentation
        """
        parameter_editor._local_filesystem.doc_dict = {"PARAM1": {}}
        assert parameter_editor.parameter_documentation_available() is True

        parameter_editor._local_filesystem.doc_dict = {}
        assert parameter_editor.parameter_documentation_available() is False

    def test_gui_reads_enum_choices_from_parameter_documentation(self, parameter_editor: ParameterEditor) -> None:
        """
        Plugin controls can populate choices without exposing filesystem internals.

        GIVEN: RC channel option values in the loaded parameter documentation
        WHEN: The parameter editor's public enum-choice accessor is queried
        THEN: The numeric choice labels are returned without changing the metadata
        """
        parameter_editor._local_filesystem.doc_dict = {"RC6_OPTION": {"values": {"0": "Disabled", "300": "QuickTune"}}}

        assert parameter_editor.get_parameter_choices("RC6_OPTION") == {"0": "Disabled", "300": "QuickTune"}
        assert parameter_editor.get_parameter_choices("UNKNOWN_PARAMETER") == {}

    def test_gui_reads_the_configuration_phases_from_the_project(self, parameter_editor: ParameterEditor) -> None:
        """
        Configuration phases come from the loaded project.

        GIVEN: A project declaring configuration phases
        WHEN: The phases are requested
        THEN: The project phases are returned
        """
        phases = {"Tune": MagicMock()}
        parameter_editor._local_filesystem.configuration_phases = phases

        assert parameter_editor.configuration_phases() is phases

    def test_gui_reads_the_progress_bar_phase_weights_from_the_project(self, parameter_editor: ParameterEditor) -> None:
        """
        Phase weights for the progress bar are delegated to the project.

        GIVEN: A project able to weight its phases
        WHEN: The sorted phases are requested for a given last step
        THEN: The project is queried with that step number
        """
        expected = {"Tune": MagicMock()}
        parameter_editor._local_filesystem.get_sorted_phases_with_end_and_weight.return_value = expected

        assert parameter_editor.get_sorted_phases_with_end_and_weight(25) is expected
        parameter_editor._local_filesystem.get_sorted_phases_with_end_and_weight.assert_called_once_with(25)

    def test_gui_reads_the_step_instructions_popup_from_the_project(self, parameter_editor: ParameterEditor) -> None:
        """
        The optional instructions popup of a step comes from the project.

        GIVEN: A step declaring an instructions popup
        WHEN: The popup is requested
        THEN: The project data is returned
        """
        popup = {"text": "Do this first"}
        parameter_editor._local_filesystem.get_instructions_popup.return_value = popup

        assert parameter_editor.get_instructions_popup("10_step.param") is popup

    def test_component_editor_receives_the_project_and_the_fc_parameters(self, parameter_editor: ParameterEditor) -> None:
        """
        The embedded component editor gets both the project and the live FC parameters.

        GIVEN: A connected flight controller reporting parameters
        WHEN: The component editor dependencies are requested
        THEN: The project and the FC parameters are handed over
        """
        deps = parameter_editor.get_component_editor_deps()

        assert deps.local_filesystem is parameter_editor._local_filesystem
        assert deps.fc_parameters == {"PARAM1": 1.0, "PARAM2": 3.0}


class TestFlightControllerUploadReporting:
    """Test what the user is told while parameters are uploaded to the flight controller."""

    def test_user_is_told_which_parameters_failed_to_upload(self, parameter_editor: ParameterEditor) -> None:
        """
        Parameters whose readback does not match are reported as upload errors.

        GIVEN: A flight controller returning a different value than the one uploaded
        WHEN: The uploaded parameters are validated
        THEN: The mismatching parameter is reported
        """
        errors = parameter_editor._validate_uploaded_parameters({"PARAM1": Par(1.0)}, {"PARAM1": 9.0})

        assert "PARAM1" in errors

    def test_user_sees_no_upload_error_when_the_readback_matches(self, parameter_editor: ParameterEditor) -> None:
        """
        Parameters read back with the uploaded value are not reported as errors.

        GIVEN: A flight controller returning the uploaded value
        WHEN: The uploaded parameters are validated
        THEN: No error is reported
        """
        assert parameter_editor._validate_uploaded_parameters({"PARAM1": Par(1.0)}, {"PARAM1": 1.0}) == []

    def test_a_parameter_missing_from_the_readback_is_reported_as_an_error(self, parameter_editor: ParameterEditor) -> None:
        """
        A parameter absent from the readback is reported instead of being silently accepted.

        GIVEN: A flight controller that does not report the uploaded parameter
        WHEN: The uploaded parameters are validated
        THEN: The missing parameter is reported
        """
        assert parameter_editor._validate_uploaded_parameters({"PARAM1": Par(1.0)}, {}) == ["PARAM1"]


class TestParameterFileChangeWorkflow:
    """Test the orchestration that runs when the user switches configuration file."""

    @staticmethod
    def _callbacks() -> dict:
        """Build the callback set required by the file change workflow."""
        return {
            "handle_imu_temp_cal": MagicMock(),
            "handle_copy_fc_values": MagicMock(return_value="continue"),
            "handle_upload_file": MagicMock(return_value=True),
            "ask_confirmation": MagicMock(return_value=True),
            "show_error": MagicMock(),
            "show_info": MagicMock(),
        }

    def test_reselecting_the_open_file_does_no_work(self, parameter_editor: ParameterEditor) -> None:
        """
        Selecting the file that is already open short-circuits the whole workflow.

        GIVEN: The user clicks the configuration file that is already open
        WHEN: The file change workflow runs without the forced flag
        THEN: The same file stays selected and no calibration check is triggered
        """
        parameter_editor.current_file = "10_step.param"
        cb = self._callbacks()

        selected, keep_going = parameter_editor.handle_param_file_change_workflow(
            "10_step.param", forced=False, gui_complexity="simple", auto_open_documentation=False, **cb
        )

        assert (selected, keep_going) == ("10_step.param", True)
        cb["handle_imu_temp_cal"].assert_not_called()

    def test_simple_gui_users_get_the_step_documentation_opened_automatically(self, parameter_editor: ParameterEditor) -> None:
        """
        The simple GUI opens the step documentation without the user asking.

        GIVEN: A user on the simple GUI complexity switching to a new step
        WHEN: The file change workflow runs
        THEN: The documentation for the new step is opened
        """
        parameter_editor.current_file = "01_first.param"
        cb = self._callbacks()

        with (
            patch.object(parameter_editor, "_handle_file_jump_workflow", return_value="10_step.param"),
            patch.object(parameter_editor, "_repopulate_configuration_step_parameters", return_value=([], [])),
            patch.object(parameter_editor, "_download_files_for_step"),
            patch.object(parameter_editor, "open_documentation_in_browser") as mock_doc,
        ):
            parameter_editor.handle_param_file_change_workflow(
                "10_step.param", forced=False, gui_complexity="simple", auto_open_documentation=False, **cb
            )

        mock_doc.assert_called_once_with("10_step.param")

    def test_closing_the_application_disconnects_the_flight_controller(self, parameter_editor: ParameterEditor) -> None:
        """
        Choosing to close the application releases the flight controller connection.

        GIVEN: A connected flight controller and a user who chooses to close
        WHEN: The file change workflow runs
        THEN: The flight controller is disconnected and the workflow stops
        """
        parameter_editor.current_file = "01_first.param"
        parameter_editor._flight_controller.master = MagicMock()
        cb = self._callbacks()
        cb["handle_copy_fc_values"] = MagicMock(return_value="close")

        with (
            patch.object(parameter_editor, "_handle_file_jump_workflow", return_value="10_step.param"),
            patch.object(parameter_editor, "_repopulate_configuration_step_parameters", return_value=([], [])),
            patch.object(parameter_editor, "open_documentation_in_browser"),
        ):
            _selected, keep_going = parameter_editor.handle_param_file_change_workflow(
                "10_step.param", forced=False, gui_complexity="normal", auto_open_documentation=False, **cb
            )

        assert keep_going is False
        parameter_editor._flight_controller.disconnect.assert_called_once()

    def test_a_deferred_copy_decision_postpones_download_and_upload(self, parameter_editor: ParameterEditor) -> None:
        """
        A deferred FC copy decision postpones the file transfer until it is completed.

        GIVEN: The copy decision is deferred until the parameter presence check finishes
        WHEN: The file change workflow runs
        THEN: No download or upload happens yet
        AND: Completing the change downloads the file and then uploads it
        """
        parameter_editor.current_file = "01_first.param"
        cb = self._callbacks()
        cb["handle_copy_fc_values"] = MagicMock(return_value="deferred")

        with (
            patch.object(parameter_editor, "_handle_file_jump_workflow", return_value="10_step.param"),
            patch.object(parameter_editor, "_repopulate_configuration_step_parameters", return_value=([], [])),
            patch.object(parameter_editor, "_download_files_for_step") as mock_download,
            patch.object(parameter_editor, "open_documentation_in_browser"),
        ):
            selected, keep_going = parameter_editor.handle_param_file_change_workflow(
                "10_step.param", forced=False, gui_complexity="normal", auto_open_documentation=False, **cb
            )
            mock_download.assert_not_called()
            cb["handle_upload_file"].assert_not_called()
            assert (selected, keep_going) == ("10_step.param", True)

            parameter_editor.complete_param_file_change(
                "10_step.param", cb["ask_confirmation"], cb["show_error"], cb["handle_upload_file"]
            )

        mock_download.assert_called_once_with("10_step.param", cb["ask_confirmation"], cb["show_error"])
        cb["handle_upload_file"].assert_called_once_with("10_step.param")

    def test_a_downloaded_step_file_is_offered_for_upload_to_the_flight_controller(
        self, parameter_editor: ParameterEditor
    ) -> None:
        """
        A step file fetched from a URL is immediately offered for upload.

        GIVEN: A step whose file was downloaded from a URL
        WHEN: The file change workflow runs
        THEN: The upload callback is invoked for that file
        """
        parameter_editor.current_file = "01_first.param"
        cb = self._callbacks()

        with (
            patch.object(parameter_editor, "_handle_file_jump_workflow", return_value="10_step.param"),
            patch.object(parameter_editor, "_repopulate_configuration_step_parameters", return_value=([], [])),
            patch.object(parameter_editor, "_download_files_for_step"),
            patch.object(parameter_editor, "open_documentation_in_browser"),
        ):
            parameter_editor.handle_param_file_change_workflow(
                "10_step.param", forced=False, gui_complexity="normal", auto_open_documentation=False, **cb
            )

        cb["handle_upload_file"].assert_called_once_with("10_step.param")

    def test_incomplete_downloads_still_offer_available_uploads(self, parameter_editor: ParameterEditor) -> None:
        """The upload workflow checks individual local files even when downloads were incomplete."""
        parameter_editor.current_file = "01_first.param"
        cb = self._callbacks()
        with (
            patch.object(parameter_editor, "_handle_file_jump_workflow", return_value="10_step.param"),
            patch.object(parameter_editor, "_repopulate_configuration_step_parameters", return_value=([], [])),
            patch.object(parameter_editor, "_download_files_for_step"),
            patch.object(parameter_editor, "open_documentation_in_browser"),
        ):
            selected, keep_going = parameter_editor.handle_param_file_change_workflow(
                "10_step.param", forced=False, gui_complexity="normal", auto_open_documentation=False, **cb
            )

        assert (selected, keep_going) == ("10_step.param", True)
        cb["handle_upload_file"].assert_called_once_with("10_step.param")

    def test_step_errors_and_notices_are_surfaced_to_the_user(self, parameter_editor: ParameterEditor) -> None:
        """
        Errors and notices produced while loading a step are shown to the user.

        GIVEN: A step whose repopulation produces one error and one notice
        WHEN: The file change workflow runs
        THEN: Both are shown through the matching callbacks
        """
        parameter_editor.current_file = "01_first.param"
        cb = self._callbacks()

        with (
            patch.object(parameter_editor, "_handle_file_jump_workflow", return_value="10_step.param"),
            patch.object(
                parameter_editor,
                "_repopulate_configuration_step_parameters",
                return_value=([("Error", "bad expression")], [("Notice", "value derived")]),
            ),
            patch.object(parameter_editor, "_download_files_for_step"),
            patch.object(parameter_editor, "open_documentation_in_browser"),
        ):
            parameter_editor.handle_param_file_change_workflow(
                "10_step.param", forced=False, gui_complexity="normal", auto_open_documentation=False, **cb
            )

        cb["show_error"].assert_called_once_with("Error", "bad expression")
        cb["show_info"].assert_called_once_with("Notice", "value derived")


class TestDuplicateParameterRemoval:
    """Test the removal of duplicate parameters detected while loading a step."""

    def test_a_duplicate_present_in_the_file_is_tracked_as_deleted(self, parameter_editor: ParameterEditor) -> None:
        """
        A duplicate that exists in the file on disk is tracked so the deletion gets saved.

        GIVEN: A step reporting a duplicate that exists in the file
        WHEN: The configuration step is repopulated
        THEN: The duplicate is removed and tracked as deleted
        """
        step_file = "10_step.param"
        parameter_editor.current_file = step_file
        parameter_editor._local_filesystem.configuration_steps = {}
        parameter_editor._local_filesystem.forced_parameters = {}
        parameter_editor._local_filesystem.file_parameters = {step_file: ParDict({"DUP_PARAM": Par(1.0)})}

        with patch.object(
            parameter_editor._config_step_processor,
            "process_configuration_step",
            return_value=({"DUP_PARAM": MagicMock()}, [], [], {"DUP_PARAM"}, [], {}, set()),
        ):
            parameter_editor._repopulate_configuration_step_parameters()

        assert "DUP_PARAM" not in parameter_editor.current_step_parameters
        assert "DUP_PARAM" in parameter_editor._deleted_parameters

    def test_a_duplicate_absent_from_the_file_is_removed_without_a_deletion_record(
        self, parameter_editor: ParameterEditor
    ) -> None:
        """
        A duplicate that only exists in memory is dropped without recording a file deletion.

        GIVEN: A step reporting a duplicate absent from the file on disk
        WHEN: The configuration step is repopulated
        THEN: The duplicate is removed but no deletion is tracked
        """
        step_file = "10_step.param"
        parameter_editor.current_file = step_file
        parameter_editor._local_filesystem.configuration_steps = {}
        parameter_editor._local_filesystem.forced_parameters = {}
        parameter_editor._local_filesystem.file_parameters = {step_file: ParDict()}

        with patch.object(
            parameter_editor._config_step_processor,
            "process_configuration_step",
            return_value=({"DUP_PARAM": MagicMock()}, [], [], {"DUP_PARAM"}, [], {}, set()),
        ):
            parameter_editor._repopulate_configuration_step_parameters()

        assert "DUP_PARAM" not in parameter_editor.current_step_parameters
        assert "DUP_PARAM" not in parameter_editor._deleted_parameters


class TestParameterAdditionFromFlightController:
    """Test adding parameters whose names are validated against the connected flight controller."""

    def test_user_can_add_a_parameter_known_only_to_the_flight_controller(self, parameter_editor: ParameterEditor) -> None:
        """
        A parameter reported by the flight controller can be added even without documentation.

        GIVEN: A connected FC reporting a parameter absent from the file
        WHEN: The user adds it
        THEN: The parameter is added and tracked
        """
        parameter_editor.current_file = "test_file.param"
        parameter_editor._local_filesystem.file_parameters = {"test_file.param": ParDict()}
        parameter_editor._local_filesystem.doc_dict = {}
        parameter_editor._flight_controller.fc_parameters = {"FC_ONLY_PARAM": 7.0}

        assert parameter_editor.add_parameter_to_current_file("FC_ONLY_PARAM") is True
        assert "FC_ONLY_PARAM" in parameter_editor._added_parameters

    def test_user_cannot_add_a_parameter_the_flight_controller_does_not_know(self, parameter_editor: ParameterEditor) -> None:
        """
        A parameter unknown to the connected flight controller is rejected.

        GIVEN: A connected FC without the requested parameter and no documentation
        WHEN: The user tries to add it
        THEN: An InvalidParameterNameError is raised
        """
        parameter_editor.current_file = "test_file.param"
        parameter_editor._local_filesystem.file_parameters = {"test_file.param": ParDict()}
        parameter_editor._local_filesystem.doc_dict = {}
        parameter_editor._flight_controller.fc_parameters = {"KNOWN_PARAM": 1.0}

        with pytest.raises(InvalidParameterNameError):
            parameter_editor.add_parameter_to_current_file("UNKNOWN_PARAM")

    def test_user_cannot_add_an_undocumented_parameter_while_an_fc_is_connected(
        self, parameter_editor: ParameterEditor
    ) -> None:
        """
        With documentation loaded and an FC connected, an unknown name is rejected on both grounds.

        GIVEN: A loaded apm.pdef.xml and a connected FC, neither knowing the parameter
        WHEN: The user tries to add it
        THEN: An InvalidParameterNameError mentioning the flight controller is raised
        """
        parameter_editor.current_file = "test_file.param"
        parameter_editor._local_filesystem.file_parameters = {"test_file.param": ParDict()}
        parameter_editor._local_filesystem.doc_dict = {"KNOWN_PARAM": {}}
        parameter_editor._flight_controller.fc_parameters = {"OTHER_PARAM": 1.0}

        with pytest.raises(InvalidParameterNameError, match="flight controller"):
            parameter_editor.add_parameter_to_current_file("UNKNOWN_PARAM")


class TestBitmaskEditorAvailability:
    """Test when the bitmask editor hint is offered for a parameter."""

    def test_bitmask_editor_is_offered_for_an_editable_bitmask_parameter(self, parameter_editor: ParameterEditor) -> None:
        """
        The bitmask editor is offered for an editable bitmask parameter.

        GIVEN: An editable bitmask parameter in the current step
        WHEN: The bitmask editor availability is checked
        THEN: It is offered
        """
        param = MagicMock(is_editable=True, is_bitmask=True)
        parameter_editor.current_step_parameters = {"BITMASK_PARAM": param}

        assert parameter_editor.should_display_bitmask_parameter_editor_usage("BITMASK_PARAM") is True

    def test_bitmask_editor_is_hidden_for_a_read_only_bitmask_parameter(self, parameter_editor: ParameterEditor) -> None:
        """
        The bitmask editor is not offered for a parameter the user cannot edit.

        GIVEN: A read-only bitmask parameter in the current step
        WHEN: The bitmask editor availability is checked
        THEN: It is not offered
        """
        param = MagicMock(is_editable=False, is_bitmask=True)
        parameter_editor.current_step_parameters = {"BITMASK_PARAM": param}

        assert parameter_editor.should_display_bitmask_parameter_editor_usage("BITMASK_PARAM") is False


class TestPluginModelFactoryContract:  # pylint: disable=too-few-public-methods
    """Test the contract between the editor and the plugin model factory."""

    def test_a_registered_plugin_without_a_model_factory_is_reported_as_an_error(
        self, parameter_editor: ParameterEditor
    ) -> None:
        """
        A plugin registered without a model factory is reported instead of returning None silently.

        GIVEN: A registered plugin whose factory yields no model and a connected FC
        WHEN: The plugin data model is requested
        THEN: A ValueError naming the plugin is raised
        """
        parameter_editor._flight_controller.master = MagicMock()

        with patch("ardupilot_methodic_configurator.data_model_parameter_editor.plugin_factory") as mock_factory:
            mock_factory.is_registered.return_value = True
            mock_factory.create_model.return_value = None
            with pytest.raises(ValueError, match=PLUGIN_MOTOR_TEST):
                parameter_editor.create_plugin_data_model(PLUGIN_MOTOR_TEST)


@pytest.mark.parametrize(
    ("vehicle_type", "parameter_name"),
    [
        ("ArduCopter", "ATC_RAT_RLL_P"),
        ("ArduPlane", "ATC_RAT_RLL_P"),
        ("Heli", "ATC_RAT_RLL_P"),
        ("Heli", "ATC_RAT_RLL_FF"),
        ("Rover", "ATC_RAT_RLL_P"),
    ],
)
def test_user_can_read_all_tuning_results_in_csv(
    parameter_editor: ParameterEditor,
    mock_local_filesystem: MagicMock,
    tmp_path: Path,
    vehicle_type: str,
    parameter_name: str,
) -> None:
    """
    The tuning report includes the results saved in the vehicle configuration steps.

    GIVEN: Distinct gains in the default, initial, QuickTune and AutoTune results
    WHEN: The user generates the tuning report
    THEN: Every result column contains its saved gain in workflow order
    """
    filenames = [
        "13_initial_atc.param",
        "27_optional_pid_adjustment.param",
        "34_quick_tune_results.param",
        "40_autotune_roll_results.param",
        "42_autotune_pitch_results.param",
        "44_autotune_yaw_results.param",
        "46_autotune_yawd_results.param",
        "48_autotune_roll_pitch_retune_results.param",
    ]
    if vehicle_type == "Heli":
        config_path = Path(__file__).resolve().parent.parent / "ardupilot_methodic_configurator/configuration_steps_Heli.json"
        steps = json.loads(config_path.read_text(encoding="utf-8"))["steps"]
        filenames = sorted(
            name
            for name in steps
            if name.endswith(("_initial_atc.param", "_optional_pid_adjustment.param", "_quick_tune_results.param"))
            or ("_autotune_" in name and name.endswith("_results.param"))
        )
    elif vehicle_type == "Rover":
        filenames[0] = "17_initial_atc.param"
    mock_local_filesystem.vehicle_type = vehicle_type
    mock_local_filesystem.vehicle_dir = str(tmp_path)
    mock_local_filesystem.param_default_dict = ParDict({parameter_name: Par(0.1)})
    mock_local_filesystem.file_parameters = {
        name: ParDict({parameter_name: Par(index / 10)}) for index, name in enumerate(filenames, start=2)
    }

    parameter_editor._update_tuning_report()

    with (tmp_path / "tuning_report.csv").open(encoding="utf-8", newline="") as report:
        rows = list(csv.reader(report))
    assert rows[0] == ["param", "00_default.param", *filenames]
    gains = next(row for row in rows if row[0] == parameter_name)
    assert [float(value) for value in gains[1:]] == pytest.approx([index / 10 for index in range(1, len(filenames) + 2)])


@pytest.mark.parametrize(
    ("firmware_version", "prefix"),
    [
        ("4.6.3", "ATC_ACCEL"),
        ("4.7.0rc1", "ATC_ACCEL"),
        ("4.7.0", "ATC_ACC"),
        ("4.7.3", "ATC_ACC"),
        ("4.10.0", "ATC_ACC"),
        ("", "ATC_ACCEL"),
        ("invalid", "ATC_ACCEL"),
    ],
)
def test_tuning_report_selects_acceleration_names_by_firmware_version(
    parameter_editor: ParameterEditor,
    mock_local_filesystem: MagicMock,
    tmp_path: Path,
    firmware_version: str,
    prefix: str,
) -> None:
    """
    The tuning report uses the acceleration parameters for the project firmware.

    GIVEN: Both old and new acceleration names are present in the parameter files.
    WHEN: A report is generated for a specific firmware version.
    THEN: The report uses the corresponding names and reads only those values.
    """
    mock_local_filesystem.fw_version = firmware_version
    mock_local_filesystem.vehicle_type = "ArduCopter"
    mock_local_filesystem.vehicle_dir = str(tmp_path)
    mock_local_filesystem.param_default_dict = ParDict(
        {
            "ATC_ACCEL_P_MAX": Par(110000.0),
            "ATC_ACC_P_MAX": Par(1100.0),
        }
    )
    mock_local_filesystem.file_parameters = {
        "13_initial_atc.param": ParDict(
            {
                "ATC_ACCEL_P_MAX": Par(116700.0),
                "ATC_ACC_P_MAX": Par(1167.0),
                "ATC_ACCEL_R_MAX": Par(0.0),
            }
        )
    }

    parameter_editor._update_tuning_report()

    with (tmp_path / "tuning_report.csv").open(encoding="utf-8", newline="") as report:
        rows = list(csv.reader(report))
    data = {row[0]: row for row in rows[1:]}
    other_prefix = "ATC_ACCEL" if prefix == "ATC_ACC" else "ATC_ACC"
    for axis in ("P", "R", "Y"):
        assert f"{prefix}_{axis}_MAX" in data
        assert f"{other_prefix}_{axis}_MAX" not in data
    pitch = data[f"{prefix}_P_MAX"]
    assert float(pitch[1]) == (1100.0 if prefix == "ATC_ACC" else 110000.0)
    assert float(pitch[2]) == (1167.0 if prefix == "ATC_ACC" else 116700.0)
    roll = data[f"{prefix}_R_MAX"]
    assert roll[2] == ("" if prefix == "ATC_ACC" else "0.0")


@pytest.mark.parametrize(
    ("filename", "gain_names"),
    [
        ("43_autotune_roll_pitch_ff_results.param", ("ATC_RAT_PIT_FF", "ATC_RAT_RLL_FF")),
        ("47_autotune_pitch_rate_pd_results.param", ("ATC_RAT_PIT_P", "ATC_RAT_PIT_I", "ATC_RAT_PIT_D")),
        ("51_autotune_roll_rate_pd_results.param", ("ATC_RAT_RLL_P", "ATC_RAT_RLL_I", "ATC_RAT_RLL_D")),
        (
            "55_autotune_roll_pitch_angle_p_results.param",
            ("ATC_ANG_PIT_P", "ATC_ANG_RLL_P", "ATC_ACCEL_P_MAX", "ATC_ACCEL_R_MAX"),
        ),
        ("63_autotune_yaw_angle_p_results.param", ("ATC_ANG_YAW_P", "ATC_ACCEL_Y_MAX")),
        (
            "64_autotune_roll_results.param",
            ("ATC_ANG_RLL_P", "ATC_RAT_RLL_P", "ATC_RAT_RLL_I", "ATC_RAT_RLL_D", "ATC_RAT_RLL_FF", "ATC_ACCEL_R_MAX"),
        ),
        (
            "66_autotune_pitch_results.param",
            ("ATC_ANG_PIT_P", "ATC_RAT_PIT_P", "ATC_RAT_PIT_I", "ATC_RAT_PIT_D", "ATC_RAT_PIT_FF", "ATC_ACCEL_P_MAX"),
        ),
        (
            "68_autotune_yaw_results.param",
            ("ATC_ANG_YAW_P", "ATC_RAT_YAW_P", "ATC_RAT_YAW_I", "ATC_RAT_YAW_D", "ATC_RAT_YAW_FF", "ATC_ACCEL_Y_MAX"),
        ),
        (
            "70_autotune_yawd_results.param",
            ("ATC_ANG_YAW_P", "ATC_RAT_YAW_P", "ATC_RAT_YAW_I", "ATC_RAT_YAW_D", "ATC_RAT_YAW_FF", "ATC_ACCEL_Y_MAX"),
        ),
        (
            "72_autotune_roll_pitch_retune_results.param",
            (
                "ATC_ANG_PIT_P",
                "ATC_RAT_PIT_P",
                "ATC_RAT_PIT_I",
                "ATC_RAT_PIT_D",
                "ATC_RAT_PIT_FF",
                "ATC_ANG_RLL_P",
                "ATC_RAT_RLL_P",
                "ATC_RAT_RLL_I",
                "ATC_RAT_RLL_D",
                "ATC_RAT_RLL_FF",
                "ATC_ACCEL_P_MAX",
                "ATC_ACCEL_R_MAX",
            ),
        ),
    ],
)
@pytest.mark.parametrize("acceleration_prefix", ["ATC_ACCEL", "ATC_ACC"], ids=["4.6", "4.7"])
def test_user_can_capture_and_refresh_heli_autotune_results_from_empty_template(  # pylint: disable=too-many-locals
    tmp_path: Path,
    mock_flight_controller: MagicMock,
    filename: str,
    gain_names: tuple[str, ...],
    acceleration_prefix: str,
) -> None:
    """
    Empty helicopter result steps capture live gains and preserve saved results until readback is confirmed.

    GIVEN: The empty Heli template and a controller with the stage's gains, including unchanged defaults
    WHEN: The user saves results, reopens the step and confirms refreshing from the controller
    THEN: Only the stage's supported parameters are saved, and existing results survive until confirmation
    """
    package = Path(__file__).resolve().parent.parent / "ardupilot_methodic_configurator"
    template = package / "vehicle_templates" / "Heli" / "empty_4.7.x"
    filesystem = LocalFilesystem(
        str(tmp_path),
        "Heli",
        "",
        allow_editing_template_files=False,
        save_component_to_system_templates=False,
        load_project=False,
    )
    filesystem.configuration_steps = json.loads((package / "configuration_steps_Heli.json").read_text(encoding="utf-8"))[
        "steps"
    ]
    filesystem.param_default_dict = ParDict.from_file(str(template / "00_default.param"))
    filesystem.file_parameters = {filename: ParDict.from_file(str(template / filename))}
    expected_names = tuple(name.replace("ATC_ACCEL_", f"{acceleration_prefix}_") for name in gain_names)
    initial_values = {name: filesystem.param_default_dict.get(name, Par(10000)).value for name in expected_names}
    mock_flight_controller.fc_parameters = {name: param.value for name, param in filesystem.param_default_dict.items()}
    if acceleration_prefix == "ATC_ACCEL":
        for axis in ("P", "R", "Y"):
            mock_flight_controller.fc_parameters.pop(f"ATC_ACC_{axis}_MAX")
            mock_flight_controller.fc_parameters[f"ATC_ACCEL_{axis}_MAX"] = 10000.0
    mock_flight_controller.fc_parameters.update(initial_values)
    editor = ParameterEditor(filename, mock_flight_controller, filesystem)

    errors, _infos = editor._repopulate_configuration_step_parameters()

    assert not errors
    assert set(editor.current_step_parameters) == set(expected_names)
    editor._export_current_file(annotate_doc=False)
    saved = ParDict.from_file(str(tmp_path / filename))
    assert {name: param.value for name, param in saved.items()} == pytest.approx(initial_values)

    updated_values = {name: value * 1.1 + 0.01 for name, value in initial_values.items()}
    mock_flight_controller.fc_parameters.update(updated_values)
    filesystem.file_parameters = {filename: saved}
    editor = ParameterEditor(filename, mock_flight_controller, filesystem)
    editor._repopulate_configuration_step_parameters()
    ask_choice = MagicMock(return_value=False)
    assert editor.handle_copy_fc_values_workflow(filename, ask_choice, MagicMock()) is False
    assert {name: param.get_new_value() for name, param in editor.current_step_parameters.items()} == pytest.approx(
        initial_values
    )

    ask_choice.return_value = True
    assert editor.handle_copy_fc_values_workflow(filename, ask_choice, MagicMock()) is True
    editor._export_current_file(annotate_doc=False)
    saved = ParDict.from_file(str(tmp_path / filename))
    assert {name: param.value for name, param in saved.items()} == pytest.approx(updated_values)
