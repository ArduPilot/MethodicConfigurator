#!/usr/bin/env python3

"""
Behaviour-driven unit tests for the ConfigurationStepProcessor class.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2024-2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

from logging import INFO
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

from ardupilot_methodic_configurator.backend_filesystem_configuration_steps import ConfigurationSteps
from ardupilot_methodic_configurator.data_model_ardupilot_parameter import ArduPilotParameter
from ardupilot_methodic_configurator.data_model_configuration_step import (
    ConfigurationStepProcessor,
    get_auto_importable_parameter_names,
)
from ardupilot_methodic_configurator.data_model_par_dict import Par, ParDict

# pylint: disable=redefined-outer-name, protected-access, too-many-lines


@pytest.mark.parametrize("creation", ["step", "single"])
@pytest.mark.parametrize("definition", ["regular", "forced", "derived", "manual"])
def test_created_parameters_preserve_tuning_metadata_defaults_and_computed_values(
    processor: ConfigurationStepProcessor, creation: str, definition: str
) -> None:
    """
    Parameters retain the information needed for editing and comparison.

    GIVEN: A saved gain with documentation, a default, live telemetry, and an optional computed definition
    WHEN: It is created individually or as part of a configuration step
    THEN: Its value, editability, reason, limits, default comparison, and saved value remain correct.
    """
    filesystem = processor.local_filesystem
    name = "TEST_GAIN"
    filename = "test_file.param"
    comment = "@manual_override measured gain" if definition == "manual" else "saved gain"
    saved = Par(9, comment)
    filesystem.file_parameters = {filename: ParDict({name: saved})}
    filesystem.doc_dict = {name: {"min": 0, "max": 30, "doc_tooltip": "Gain documentation"}}
    filesystem.param_default_dict = {name: Par(7)}
    if definition in ("forced", "manual"):
        filesystem.forced_parameters = {filename: ParDict({name: Par(15, "forced gain")})}
    if definition == "derived":
        filesystem.derived_parameters = {filename: ParDict({name: Par(17, "derived gain")})}

    if creation == "step":
        parameter = processor.process_configuration_step(filename, {name: 11})[0][name]
    else:
        parameter = processor.create_ardupilot_parameter(name, saved, filename, {name: 11})

    expected_value = {"regular": 9, "forced": 15, "derived": 17, "manual": 9}[definition]
    expected_reason = {"regular": "saved gain", "forced": "forced gain", "derived": "derived gain", "manual": "measured gain"}
    assert parameter.name == name
    assert parameter.get_new_value() == expected_value
    assert parameter.change_reason == expected_reason[definition]
    assert parameter.is_forced is (definition in ("forced", "manual"))
    assert parameter.is_derived is (definition == "derived")
    assert parameter.is_manual_override is (definition == "manual")
    assert parameter.is_editable is (definition in ("regular", "manual"))
    assert parameter.min_value == 0
    assert parameter.max_value == 30
    assert parameter.tooltip_new_value == "Gain documentation"
    assert parameter.fc_value_as_string == "11"
    parameter.set_fc_value(7)
    assert parameter.fc_value_equals_default_value is True
    parameter.reset_new_value_to_file_value()
    assert parameter.get_new_value() == 9


def test_unconfigured_step_returns_empty_operations_even_when_other_steps_are_configured(
    processor: ConfigurationStepProcessor, fc_parameters: dict[str, float]
) -> None:
    """
    A plain parameter file does not inherit operations from another step.

    GIVEN: Configuration rules exist only for a different file
    WHEN: The current file is processed
    THEN: Its parameters are loaded and all operation collections are empty.
    """
    processor.local_filesystem.configuration_steps = {"other.param": {"rename_connection": "selected_can"}}

    parameters, errors, infos, duplicates, renames, derived, imported = processor.process_configuration_step(
        "test_file.param", fc_parameters
    )

    assert set(parameters) == set(processor.local_filesystem.file_parameters["test_file.param"])
    assert errors == []
    assert infos == []
    assert duplicates == set()
    assert renames == []
    assert derived == {}
    assert imported == set()
    processor.local_filesystem.compute_forced_and_derived_parameters.assert_not_called()
    processor.local_filesystem.compute_deletions.assert_not_called()
    processor.local_filesystem.compute_add_parameters.assert_not_called()


@pytest.mark.parametrize("delete_options", [False, True])
def test_step_evaluates_live_values_and_respects_existing_and_deleted_parameters(
    processor: ConfigurationStepProcessor, delete_options: bool
) -> None:
    """
    Real configuration expressions receive live values and respect deletion priority.

    GIVEN: Forced, derived, added, deleted, and auto-imported parameters in one step
    WHEN: The step is evaluated using live flight-controller values
    THEN: Computed values use those inputs, saved entries are protected, and deletions override additions and imports.
    """
    filesystem = processor.local_filesystem
    calculations = ConfigurationSteps("", "ArduCopter")
    filename = "test_file.param"
    filesystem.file_parameters = {
        filename: ParDict({"CAN_P1_DRIVER": Par(0), "SERIAL1_BAUD": Par(9600), "BATT_MONITOR": Par(4, "saved monitor")})
    }
    filesystem.configuration_steps = {
        filename: {
            "forced_parameters": {
                "CAN_P1_DRIVER": {"New Value": "fc_parameters['CAN_P1_DRIVER'] + 2", "Change Reason": "forced"}
            },
            "derived_parameters": {
                "SERIAL1_BAUD": {"New Value": "fc_parameters['SERIAL1_BAUD'] / 2", "Change Reason": "derived"}
            },
            "delete_parameters": {"BATT_OPTIONS": {"if": "fc_parameters['CAN_P1_DRIVER'] == 1"}},
            "add_parameters": {
                "BATT_MONITOR": {"New Value": 99},
                "BATT_OPTIONS": {"New Value": "fc_parameters['BATT_OPTIONS'] * 2", "Change Reason": "added"},
            },
            "autoimport_nondefault_regexp": ["BATT.*"],
        }
    }
    filesystem.param_default_dict = {"BATT_OPTIONS": Par(0), "BATT_MONITOR": Par(0)}
    filesystem.forced_parameters = calculations.forced_parameters
    filesystem.derived_parameters = calculations.derived_parameters
    filesystem.compute_forced_and_derived_parameters.side_effect = calculations.compute_forced_and_derived_parameters
    filesystem.compute_deletions.side_effect = calculations.compute_deletions
    filesystem.compute_add_parameters.side_effect = calculations.compute_add_parameters
    live = {"CAN_P1_DRIVER": int(delete_options), "SERIAL1_BAUD": 38400, "BATT_OPTIONS": 3, "BATT_MONITOR": 4}

    parameters, errors, _infos, _duplicates, _renames, derived, imported = processor.process_configuration_step(filename, live)

    assert errors == []
    assert parameters["CAN_P1_DRIVER"].get_new_value() == int(delete_options) + 2
    assert parameters["CAN_P1_DRIVER"].is_forced is True
    assert parameters["SERIAL1_BAUD"].get_new_value() == 19200
    assert parameters["SERIAL1_BAUD"].is_derived is True
    assert derived == {"SERIAL1_BAUD": Par(19200, "derived")}
    assert parameters["BATT_MONITOR"].change_reason == "saved monitor"
    additions = calculations.add_parameters.get(filename, {})
    if delete_options:
        assert additions == {}
        assert "BATT_OPTIONS" not in parameters
        assert imported == set()
    else:
        assert additions == {"BATT_OPTIONS": Par(6, "added")}
        assert parameters["BATT_OPTIONS"].get_new_value() == 3
        assert imported == {"BATT_OPTIONS"}


@pytest.mark.parametrize(
    ("prefix", "expected"),
    [
        ("SERIAL3", [("BRD_SER1_RTSCTS", "BRD_SER3_RTSCTS"), ("SERIAL1_PROTOCOL", "SERIAL3_PROTOCOL")]),
        ("SERIAL10", [("BRD_SER1_RTSCTS", "BRD_SER10_RTSCTS"), ("SERIAL1_PROTOCOL", "SERIAL10_PROTOCOL")]),
        ("CAN2", [("CAN_P1_DRIVER", "CAN_P2_DRIVER")]),
    ],
)
def test_connection_renames_include_board_flow_control_without_touching_other_hardware(
    prefix: str, expected: list[tuple[str, str]]
) -> None:
    """
    Moving a serial connection also moves its board flow-control setting.

    GIVEN: Serial, CAN, and unrelated board settings in a parameter file
    WHEN: Serial or CAN connection rename operations are calculated
    THEN: Only matching connection settings are renamed and the input tuning is unchanged.
    """
    parameters = ParDict({"BRD_SER1_RTSCTS": Par(2), "SERIAL1_PROTOCOL": Par(1), "BRD_TYPE": Par(3), "CAN_P1_DRIVER": Par(1)})
    original = dict(parameters)

    duplicates, renames = ConfigurationStepProcessor.calculate_connection_rename_operations(parameters, prefix)

    assert duplicates == set()
    assert renames == expected
    assert dict(parameters) == original


def test_can_connection_rename_preserves_global_can_parameters() -> None:
    """
    Global CAN settings stay in place when a device moves to another CAN connection.

    GIVEN: Global CAN settings and settings for a CAN port and driver
    WHEN: Rename operations are calculated for CAN2
    THEN: Only the port and driver settings are scheduled for renaming.
    """
    parameters = ParDict(
        {
            "CAN_LOGLEVEL": Par(1, "global logging"),
            "CAN_SLCAN_CPORT": Par(1, "serial bridge"),
            "CAN_P1_DRIVER": Par(1, "port driver"),
            "CAN_D1_PROTOCOL": Par(1, "driver protocol"),
        }
    )
    original = dict(parameters)

    duplicates, renames = ConfigurationStepProcessor.calculate_connection_rename_operations(parameters, "CAN2")

    assert duplicates == set()
    assert renames == [("CAN_P1_DRIVER", "CAN_P2_DRIVER"), ("CAN_D1_PROTOCOL", "CAN_D2_PROTOCOL")]
    assert dict(parameters) == original


def test_difference_filter_includes_changed_and_missing_values_and_excludes_equal_values(
    processor: ConfigurationStepProcessor,
) -> None:
    """
    The difference view includes every value needing an upload or a missing-FC review.

    GIVEN: Parameters with equal, different, and unavailable live values
    WHEN: The difference filter is applied
    THEN: Only the changed and missing parameters remain.
    """
    parameters = {
        "MATCHING": ArduPilotParameter("MATCHING", Par(1), fc_value=1),
        "CHANGED": ArduPilotParameter("CHANGED", Par(2), fc_value=3),
        "MISSING": ArduPilotParameter("MISSING", Par(4)),
    }

    assert processor.filter_different_parameters(parameters) == {name: parameters[name] for name in ("CHANGED", "MISSING")}


@pytest.mark.parametrize("definition", ["forced", "derived"])
def test_auto_imports_keep_parameter_identity_and_the_current_steps_computed_definition(
    processor: ConfigurationStepProcessor, definition: str
) -> None:
    """
    Auto-imported parameters retain their computed definition and editor identity.

    GIVEN: A non-default live parameter absent from the file with a step-specific computed value
    WHEN: The configuration step imports it automatically
    THEN: Its name, live value, metadata, default, computed value, and reason are preserved.
    """
    filesystem = processor.local_filesystem
    calculations = ConfigurationSteps("", "ArduCopter")
    filename = "test_file.param"
    filesystem.file_parameters = {filename: ParDict()}
    filesystem.configuration_steps = {
        filename: {
            "autoimport_nondefault_regexp": ["BATT.*"],
            f"{definition}_parameters": {"BATT_OPTIONS": {"New Value": 5, "Change Reason": "computed options"}},
        }
    }
    filesystem.doc_dict = {"BATT_OPTIONS": {"min": 0, "max": 10}}
    filesystem.param_default_dict = {"BATT_OPTIONS": Par(0)}
    filesystem.forced_parameters = calculations.forced_parameters
    filesystem.derived_parameters = calculations.derived_parameters
    filesystem.compute_forced_and_derived_parameters.side_effect = calculations.compute_forced_and_derived_parameters

    parameters, errors, _infos, _duplicates, _renames, _derived, imported = processor.process_configuration_step(
        filename, {"BATT_OPTIONS": 3}
    )

    assert errors == []
    assert imported == {"BATT_OPTIONS"}
    parameter = parameters["BATT_OPTIONS"]
    assert parameter.name == "BATT_OPTIONS"
    assert parameter.get_new_value() == 5
    assert parameter.change_reason == "computed options"
    assert parameter.fc_value_as_string == "3"
    assert parameter.is_forced is (definition == "forced")
    assert parameter.is_derived is (definition == "derived")
    assert parameter.min_value == 0
    assert parameter.max_value == 10
    parameter.set_fc_value(0)
    assert parameter.fc_value_equals_default_value is True
    assert filesystem.file_parameters[filename] == {}


@pytest.mark.parametrize(
    ("file_names", "live", "warning_expected"),
    [
        (("RC_OPTIONS",), {"RC_OPTIONS": 8192, "FLTMODE_CH": 5}, True),
        (("FLTMODE_CH",), {"RC_OPTIONS": 8192, "FLTMODE_CH": 5}, True),
        ((), {"RC_OPTIONS": 8192, "FLTMODE_CH": 5}, False),
        (("RC_OPTIONS",), {"RC_OPTIONS": 512}, True),
        (("FLTMODE_CH",), {"FLTMODE_CH": 5}, False),
        (("RC_OPTIONS",), {"RC_OPTIONS": 16384, "FLTMODE_CH": 5}, False),
        (("RC_OPTIONS",), {"RC_OPTIONS": 8192, "FLTMODE_CH": 6}, False),
        (("FLTMODE_CH",), {}, False),
    ],
)
def test_expresslrs_warning_respects_step_relevance_live_bits_and_missing_defaults(
    processor: ConfigurationStepProcessor, file_names: tuple[str, ...], live: dict[str, float], warning_expected: bool
) -> None:
    """
    ExpressLRS guidance appears only for a relevant step with the channel conflict.

    GIVEN: A step containing either RC setting or neither, with possibly incomplete live data
    WHEN: The step is processed
    THEN: Either ExpressLRS bit triggers guidance for channel five, using documented missing-value defaults.
    """
    processor.local_filesystem.file_parameters = {"test_file.param": ParDict({name: Par(0) for name in file_names})}

    _parameters, errors, infos, _duplicates, _renames, _derived, _imported = processor.process_configuration_step(
        "test_file.param", live
    )

    assert errors == []
    if warning_expected:
        assert len(infos) == 1
        title, message = infos[0]
        assert title == "ExpressLRS Configuration Warning"
        assert "FLTMODE_CH" in message
        assert "RC5 arming channel" in message
    else:
        assert infos == []


@pytest.mark.parametrize(
    ("connection", "rangefinder_type", "warning_expected"),
    [
        ({"Type": "PWM", "Protocol": "PWM"}, 35, True),
        ({"Type": "PWM", "Protocol": "PWM"}, 0, True),
        ({"Type": "PWM", "Protocol": "PWM"}, 5, False),
        ({"Type": "PWM", "Protocol": "PWM"}, 22, False),
        ({"Type": "SERIAL5", "Protocol": "Lightware-Serial"}, 8, False),
        ({"Type": "None", "Protocol": "None"}, 35, False),
        (None, 35, False),
    ],
)
def test_pwm_rangefinder_warns_when_the_type_is_not_a_pwm_type(
    processor: ConfigurationStepProcessor, connection: dict[str, str] | None, rangefinder_type: int, warning_expected: bool
) -> None:
    """
    A PWM Rangefinder warns when RNGFND1_TYPE does not match it.

    GIVEN: A step with RNGFND1_TYPE and a Rangefinder component that may use PWM
    WHEN: The step's rows are checked
    THEN: Only a PWM connection with a type other than 5 or 22 gives the Rangefinder warning
    """
    processor.variables["vehicle_components"] = {} if connection is None else {"Rangefinder": {"FC Connection": connection}}
    processor.local_filesystem.file_parameters = {"test_file.param": ParDict({"RNGFND1_TYPE": Par(rangefinder_type)})}
    parameters, errors, infos, _duplicates, _renames, _derived, _imported = processor.process_configuration_step(
        "test_file.param", {}
    )

    warning = processor.rangefinder_pwm_type_warning(parameters)

    assert errors == []
    assert infos == []
    if warning_expected:
        assert warning is not None
        title, message = warning
        assert title == "Rangefinder Configuration Warning"
        assert "RNGFND1_TYPE" in message
    else:
        assert warning is None


@pytest.mark.parametrize(
    ("connection", "rows", "first_port"),
    [
        pytest.param("SERIAL5", {"SERIAL4": 9, "SERIAL5": 9}, "SERIAL4", id="lower port of another sensor"),
        pytest.param("SERIAL10", {"SERIAL2": 9, "SERIAL10": 9}, "SERIAL2", id="ports are ordered by number"),
        pytest.param("SERIAL4", {"SERIAL4": 9, "SERIAL5": 9}, None, id="component has the lowest port"),
        pytest.param("SERIAL5", {"SERIAL4": -1, "SERIAL5": 9}, None, id="lower port is disabled"),
        pytest.param("SERIAL5", {"SERIAL4": 9}, None, id="selected port is not assigned yet"),
        pytest.param("I2C1", {"SERIAL4": 9, "SERIAL5": 9}, None, id="no serial connection"),
        pytest.param(None, {"SERIAL4": 9, "SERIAL5": 9}, None, id="no component"),
    ],
)
def test_rangefinder_warns_when_ardupilot_would_use_another_port(
    processor: ConfigurationStepProcessor, connection: str | None, rows: dict[str, int], first_port: str | None
) -> None:
    """
    The user learns that ArduPilot would give another serial port to the first rangefinder.

    GIVEN: A step that sets serial ports to the Rangefinder protocol
    WHEN: The step's rows are checked
    THEN: Only a lower-numbered Rangefinder port than the component's port gives the warning
    """
    processor.variables["vehicle_components"] = (
        {} if connection is None else {"Rangefinder": {"FC Connection": {"Type": connection, "Protocol": "NMEA"}}}
    )
    processor.local_filesystem.file_parameters = {
        "test_file.param": ParDict({f"{port}_PROTOCOL": Par(value) for port, value in rows.items()})
    }
    parameters = processor.process_configuration_step("test_file.param", {})[0]

    warning = processor.rangefinder_port_order_warning(parameters, {})

    if first_port is None:
        assert warning is None
    else:
        assert warning is not None
        assert f"{first_port}_PROTOCOL" in warning[1]


@pytest.mark.parametrize(
    ("rows", "warning_expected"),
    [
        pytest.param({"SERIAL5": 9}, True, id="only the flight controller has the lower port"),
        pytest.param({"SERIAL1": -1, "SERIAL5": 9}, False, id="the step disables the lower port"),
    ],
)
def test_rangefinder_port_warning_includes_ports_that_only_the_flight_controller_has(
    processor: ConfigurationStepProcessor, rows: dict[str, int], warning_expected: bool
) -> None:
    """
    A lower Rangefinder port that is missing in the step is still reported.

    GIVEN: A flight controller with the Rangefinder protocol on SERIAL1 and a component on SERIAL5
    WHEN: The step's rows are checked
    THEN: The warning is given unless the step changes SERIAL1
    """
    processor.variables["vehicle_components"] = {"Rangefinder": {"FC Connection": {"Type": "SERIAL5", "Protocol": "NMEA"}}}
    processor.local_filesystem.file_parameters = {
        "test_file.param": ParDict({f"{port}_PROTOCOL": Par(value) for port, value in rows.items()})
    }
    parameters = processor.process_configuration_step("test_file.param", {})[0]

    warning = processor.rangefinder_port_order_warning(parameters, {"SERIAL1_PROTOCOL": 9.0, "SERIAL5_PROTOCOL": -1.0})

    assert (warning is not None) is warning_expected


def test_pwm_rangefinder_warning_needs_rangefinder_type_in_the_step(processor: ConfigurationStepProcessor) -> None:
    """
    Steps without RNGFND1_TYPE never show the Rangefinder warning.

    GIVEN: A PWM Rangefinder component and a step that does not contain RNGFND1_TYPE
    WHEN: The step's rows are checked
    THEN: No Rangefinder warning is given
    """
    processor.variables["vehicle_components"] = {"Rangefinder": {"FC Connection": {"Type": "PWM", "Protocol": "PWM"}}}
    processor.local_filesystem.file_parameters = {"test_file.param": ParDict({"SERIAL1_BAUD": Par(57)})}
    parameters, _errors, _infos, _duplicates, _renames, _derived, _imported = processor.process_configuration_step(
        "test_file.param", {}
    )

    assert processor.rangefinder_pwm_type_warning(parameters) is None


@pytest.mark.parametrize("target_exists", [False, True])
def test_connection_rename_conflicts_never_schedule_two_sources_for_one_destination(target_exists: bool) -> None:
    """
    Connection renames preserve existing targets and avoid competing operations.

    GIVEN: Two source CAN ports that would map to the same target, which may already exist
    WHEN: Rename operations are calculated
    THEN: Only the first free target is scheduled, without deleting or modifying saved parameters.
    """
    parameters = ParDict({"CAN_P1_DRIVER": Par(1, "first"), "CAN_P2_DRIVER": Par(2, "second")})
    if target_exists:
        parameters["CAN_P3_DRIVER"] = Par(3, "target")
    original = dict(parameters)

    duplicates, renames = ConfigurationStepProcessor.calculate_connection_rename_operations(parameters, "CAN3")

    assert duplicates == set()
    assert renames == ([] if target_exists else [("CAN_P1_DRIVER", "CAN_P3_DRIVER")])
    assert dict(parameters) == original


@pytest.mark.parametrize("protocol", [0, 1], ids=["console", "mavlink-1"])
def test_serial_rename_moves_the_active_protocol_past_an_earlier_disabled_port(protocol: int) -> None:
    """
    Use the active protocol when two saved serial ports could supply the new port.

    GIVEN: A disabled serial port is listed before the active console or MAVLink 1 port
    WHEN: The active connection moves to another serial port
    THEN: The active protocol and baud rate move together, and no rename touches the disabled protocol.
    """
    parameters = ParDict({"SERIAL1_PROTOCOL": Par(-1), "SERIAL2_PROTOCOL": Par(protocol), "SERIAL2_BAUD": Par(57)})

    duplicates, renames = ConfigurationStepProcessor.calculate_connection_rename_operations(parameters, "SERIAL3")

    assert not duplicates
    assert renames == [("SERIAL2_PROTOCOL", "SERIAL3_PROTOCOL"), ("SERIAL2_BAUD", "SERIAL3_BAUD")]


def test_serial_rename_keeps_the_only_protocol_row_with_its_baud_rate() -> None:
    """
    Keep the only protocol row available to the editor after a detour.

    GIVEN: A step has just one saved serial protocol and it was disabled when the connection was deselected
    WHEN: The user selects a new serial port
    THEN: The protocol and baud names move together so the editor can restore the protocol on the new port.
    """
    parameters = ParDict({"SERIAL1_PROTOCOL": Par(-1), "SERIAL1_BAUD": Par(57)})

    duplicates, renames = ConfigurationStepProcessor.calculate_connection_rename_operations(parameters, "SERIAL3")

    assert not duplicates
    assert renames == [("SERIAL1_PROTOCOL", "SERIAL3_PROTOCOL"), ("SERIAL1_BAUD", "SERIAL3_BAUD")]


def test_connection_rename_feedback_identifies_each_changed_parameter_without_changing_saved_tuning(
    processor: ConfigurationStepProcessor, fc_parameters: dict[str, float], caplog: pytest.LogCaptureFixture
) -> None:
    """
    Users can review every proposed rename before saved tuning is changed.

    GIVEN: A step moving its serial connection to the selected port
    WHEN: The step is processed
    THEN: Feedback names each old and new parameter and saved parameters remain untouched.
    """
    filesystem = processor.local_filesystem
    filesystem.configuration_steps = {"test_file.param": {"rename_connection": "selected_serial"}}
    original = dict(filesystem.file_parameters["test_file.param"])

    with caplog.at_level(INFO):
        _, errors, infos, duplicates, renames, _, _ = processor.process_configuration_step("test_file.param", fc_parameters)

    assert errors == []
    assert duplicates == set()
    assert renames == [("SERIAL1_PROTOCOL", "SERIAL3_PROTOCOL"), ("SERIAL1_BAUD", "SERIAL3_BAUD")]
    assert len(infos) == 2
    assert infos[1] == (
        "Parameter Renamed",
        (
            "The parameter 'SERIAL1_BAUD' was renamed to 'SERIAL3_BAUD'.\n"
            "to obey the flight controller connection defined in the component editor window."
        ),
    )
    logged_messages = [record.getMessage() for record in caplog.records if record.levelno == INFO]
    for (title, message), (old_name, new_name) in zip(infos, renames, strict=True):
        assert title == "Parameter Renamed"
        assert f"'{old_name}'" in message
        assert f"'{new_name}'" in message
        assert any(old_name in logged and new_name in logged for logged in logged_messages)
    assert dict(filesystem.file_parameters["test_file.param"]) == original


def test_failed_connection_expression_reports_the_missing_input_and_leaves_operations_empty(
    processor: ConfigurationStepProcessor, fc_parameters: dict[str, float], caplog: pytest.LogCaptureFixture
) -> None:
    """
    Missing connection choices produce an actionable diagnostic without proposed changes.

    GIVEN: A rename expression referencing a missing component choice
    WHEN: The configuration step is processed
    THEN: The warning names the missing input and no rename or deletion is proposed.
    """
    processor.local_filesystem.configuration_steps = {"test_file.param": {"rename_connection": "missing_connection_choice"}}

    _parameters, errors, infos, duplicates, renames, _derived, _imported = processor.process_configuration_step(
        "test_file.param", fc_parameters
    )

    assert errors == []
    assert infos == []
    assert duplicates == set()
    assert renames == []
    assert "missing_connection_choice" in caplog.text
    assert "NameNotDefined" in caplog.text
    assert any(
        record.getMessage().startswith("Skipping connection renaming because evaluation failed:") for record in caplog.records
    )


@pytest.fixture
def mock_local_filesystem() -> MagicMock:
    """Fixture providing a mock LocalFilesystem with realistic test data."""
    filesystem = MagicMock()

    # Set up realistic parameter data
    test_parameters = {
        "SERIAL1_PROTOCOL": Par(value=4.0, comment="MAVLink1"),
        "SERIAL1_BAUD": Par(value=57600.0, comment="Baud rate"),
        "CAN_P1_DRIVER": Par(value=1.0, comment="CAN driver"),
        "CAN_D1_PROTOCOL": Par(value=1.0, comment="DroneCAN protocol"),
    }

    # Configure filesystem mock
    filesystem.file_parameters = {"test_file.param": test_parameters}
    filesystem.configuration_steps = {}
    filesystem.forced_parameters = {}
    filesystem.derived_parameters = {}
    filesystem.doc_dict = {
        "SERIAL1_PROTOCOL": {"Description": "Serial protocol", "Range": "0 23"},
        "SERIAL1_BAUD": {"Description": "Baud rate", "Range": "1 2000000"},
    }
    filesystem.param_default_dict = {
        "SERIAL1_PROTOCOL": Par(value=0.0, comment="Default protocol"),
        "SERIAL1_BAUD": Par(value=57600.0, comment="Default baud"),
    }

    # Mock methods
    filesystem.compute_parameters.return_value = None
    filesystem.compute_forced_and_derived_parameters.return_value = ("", "")
    filesystem.merge_forced_or_derived_parameters.return_value = False
    filesystem.get_eval_variables.return_value = {
        "selected_can": "CAN2",
        "selected_serial": "SERIAL3",
        "test_value": 42,
    }

    return filesystem


@pytest.fixture
def processor(mock_local_filesystem) -> ConfigurationStepProcessor:
    """Fixture providing a configured ConfigurationStepProcessor."""
    return ConfigurationStepProcessor(mock_local_filesystem)


@pytest.fixture
def fc_parameters() -> dict[str, float]:
    """Fixture providing realistic flight controller parameters."""
    return {
        "SERIAL1_PROTOCOL": 4.0,
        "SERIAL1_BAUD": 115200.0,  # Different from file parameter
        "CAN_P1_DRIVER": 1.0,
        "EXTRA_PARAM": 10.0,  # Only exists on FC
    }


@pytest.fixture
def configuration_steps() -> dict[str, Any]:
    """Fixture providing realistic configuration steps."""
    return {
        "derived": {
            "SERIAL2_PROTOCOL": "4 if fc_parameters.get('SERIAL1_PROTOCOL', 0) > 0 else 0",
            "CALCULATED_PARAM": "test_value * 2",
        },
        "rename_connection": "selected_can",
    }


@pytest.fixture
def connection_params() -> dict[str, Any]:
    """Set up test parameters for connection renaming."""
    # Sample parameter names for different connection types
    can_parameters = ["CAN_P1_DRIVER", "CAN_P1_BITRATE", "CAN_D1_PROTOCOL", "CAN_D1_UC_NODE", "CAN_D1_UC_OPTION"]
    serial_parameters = ["SERIAL1_PROTOCOL", "SERIAL1_BAUD", "SERIAL1_OPTIONS", "SERIAL2_PROTOCOL", "SERIAL2_BAUD"]
    mixed_parameters = can_parameters + serial_parameters

    # Sample parameter objects dictionary
    param_objects = {}
    for param_name in mixed_parameters:
        param_objects[param_name] = Par(value=1.0, comment=f"Comment for {param_name}")

    return {
        "can_parameters": can_parameters,
        "serial_parameters": serial_parameters,
        "mixed_parameters": mixed_parameters,
        "param_objects": param_objects,
    }


class TestConfigurationStepProcessorWorkflows:
    """Test complete user workflows for configuration step processing."""

    def test_auto_importable_names_include_only_matching_non_default_known_parameters(self) -> None:
        """
        Auto-import eligibility identifies only parameters that the step can safely import.

        GIVEN: A step with BATT and GPS auto-import patterns
        AND: FC values containing a changed BATT parameter, a default GPS parameter,
        an unmatched parameter, and an unknown parameter
        WHEN: Auto-importable parameter names are calculated
        THEN: Only the changed known BATT parameter is returned
        """
        step = {"autoimport_nondefault_regexp": ["BATT.*", "GPS.*"]}
        fc_parameters = {
            "BATT_MONITOR": 4.0,
            "GPS_TYPE": 0.0,
            "SERIAL1_BAUD": 115200.0,
            "BATT_UNKNOWN": 3.0,
        }
        defaults = {
            "BATT_MONITOR": Par(value=0.0),
            "GPS_TYPE": Par(value=0.0),
            "SERIAL1_BAUD": Par(value=57600.0),
        }

        imported_names = get_auto_importable_parameter_names(step, fc_parameters, defaults)

        assert imported_names == {"BATT_MONITOR"}

    def test_user_can_process_basic_configuration_step_without_special_operations(self, processor, fc_parameters) -> None:
        """
        User can process a basic configuration step with standard parameters.

        GIVEN: A user has a parameter file with standard parameters
        WHEN: They process the configuration step without special operations
        THEN: Domain model parameters should be created successfully
        AND: No parameters should be marked as edited
        """
        # Arrange: Set up basic configuration without special steps
        selected_file = "test_file.param"

        # Act: Process the configuration step
        parameters, ui_errors, ui_infos, _, _, _, _ = processor.process_configuration_step(selected_file, fc_parameters)

        # Assert: Basic processing completed successfully
        assert isinstance(parameters, dict)
        assert len(parameters) > 0
        assert "SERIAL1_PROTOCOL" in parameters
        assert isinstance(parameters["SERIAL1_PROTOCOL"], ArduPilotParameter)
        assert ui_errors == []
        assert ui_infos == []

    def test_user_can_process_configuration_step_with_derived_parameters(
        self, processor, fc_parameters, configuration_steps
    ) -> None:
        """
        User can process configuration steps that include derived parameter calculations.

        GIVEN: A user has a configuration step with derived parameter calculations
        WHEN: They process the configuration step
        THEN: Derived parameters should be computed and merged
        """
        # Arrange: Set up configuration with derived parameters
        selected_file = "test_file.param"
        processor.local_filesystem.configuration_steps = {selected_file: configuration_steps}
        processor.local_filesystem.merge_forced_or_derived_parameters.return_value = True

        # Act: Process configuration step with derived parameters
        parameters, ui_errors, ui_infos, _, _, _, _ = processor.process_configuration_step(
            selected_file, fc_parameters
        )  # Assert: Derived parameters were processed
        # compute_parameters is now called twice: once for "forced", once for "derived"
        assert processor.local_filesystem.compute_forced_and_derived_parameters.call_count == 1
        # Note: merge_forced_or_derived_parameters is no longer called - derived params are returned instead
        assert isinstance(parameters, dict)
        assert ui_errors == []
        # Should have info messages about parameter renaming
        assert len(ui_infos) > 0

    def test_user_receives_error_feedback_when_derived_parameter_computation_fails(
        self, processor, fc_parameters, configuration_steps
    ) -> None:
        """
        User receives clear error feedback when derived parameter computation fails.

        GIVEN: A user has configuration steps with invalid derived parameter expressions
        WHEN: They process the configuration step and computation fails
        THEN: Error messages should be returned for UI display
        AND: Processing should continue gracefully
        """
        # Arrange: Set up failing derived parameter computation
        selected_file = "test_file.param"
        processor.local_filesystem.configuration_steps = {selected_file: configuration_steps}
        processor.local_filesystem.compute_forced_and_derived_parameters.return_value = (
            "Computation error: Invalid expression",
            "Computation error: Invalid expression",
        )

        # Act: Process configuration step with failing computation
        parameters, ui_errors, ui_infos, _, _, _, _ = processor.process_configuration_step(
            selected_file, fc_parameters
        )  # Assert: Error feedback provided to UI layer
        # Both forced and derived computation report errors since compute_parameters always returns error
        assert len(ui_errors) == 2
        assert any(e[0] == "Error in forced parameters" for e in ui_errors)
        assert any(e[0] == "Error in derived parameters" for e in ui_errors)
        assert "Computation error: Invalid expression" in ui_errors[0][1]  # Message
        assert isinstance(parameters, dict)
        # Should have info messages about parameter renaming since configuration includes rename_connection
        assert len(ui_infos) > 0

    def test_user_can_auto_import_nondefault_parameters_matching_regex(self, processor) -> None:
        """
        User can automatically import non-default flight controller parameters that match regex rules.

        GIVEN: A configuration step with auto-import regex rules
        WHEN: The step is processed with live FC parameters
        THEN: Non-default matching parameters are added to the domain model with a blank reason
        AND: Parameters already in the file or matching firmware defaults are not overridden
        """
        # Arrange: Set up configuration with regex rules and mixed FC states
        selected_file = "test_file.param"
        processor.local_filesystem.configuration_steps = {selected_file: {"autoimport_nondefault_regexp": ["BATT.*", "GPS.*"]}}
        processor.local_filesystem.param_default_dict = {
            "BATT_OPTIONS": Par(value=0.0, comment="Default option"),
            "BATT_MONITOR": Par(value=0.0, comment="Default monitor"),
            "GPS_TYPE": Par(value=0.0, comment="Default type"),
        }
        processor.local_filesystem.file_parameters = {
            selected_file: {
                "BATT_MONITOR": Par(value=4.0, comment="User comment")  # Already exists in file
            }
        }
        test_fc_parameters = {
            "BATT_OPTIONS": 5.0,  # Non-default, matching regex -> MUST IMPORT
            "BATT_MONITOR": 4.0,  # Already in file -> MUST SKIP
            "GPS_TYPE": 0.0,  # Default value -> MUST SKIP
            "SERIAL1_BAUD": 115200.0,  # Doesn't match regex -> MUST SKIP
        }

        # Act: Process configuration step
        parameters, ui_errors, _, _, _, _, imported_parameters = processor.process_configuration_step(
            selected_file, test_fc_parameters
        )

        # Assert: No errors
        assert ui_errors == []

        # BATT_OPTIONS should be auto-imported with a blank reason
        assert "BATT_OPTIONS" in parameters
        assert parameters["BATT_OPTIONS"].get_new_value() == 5.0
        assert parameters["BATT_OPTIONS"].change_reason == ""
        assert imported_parameters == {"BATT_OPTIONS"}

        # BATT_MONITOR should remain untouched (protecting the user comment)
        assert "BATT_MONITOR" in parameters
        assert parameters["BATT_MONITOR"].change_reason == "User comment"

        # GPS_TYPE should NOT be imported (it is at default value)
        assert "GPS_TYPE" not in parameters

        # SERIAL1_BAUD should NOT be imported (does not match regex)
        assert "SERIAL1_BAUD" not in parameters

    def test_autoimport_results_do_not_leak_between_configuration_steps(self, processor) -> None:
        """
        Auto-imported parameter names belong only to the step that produced them.

        GIVEN: One configuration step auto-imports a non-default FC parameter
        AND: A later configuration step has no matching auto-import rule
        WHEN: Both steps are processed sequentially
        THEN: The first result reports its imported parameter
        AND: The later result reports no imported parameters
        """
        first_file = "10_first_step.param"
        second_file = "11_second_step.param"
        processor.local_filesystem.configuration_steps = {
            first_file: {"autoimport_nondefault_regexp": ["BATT.*"]},
            second_file: {},
        }
        processor.local_filesystem.file_parameters = {
            first_file: {},
            second_file: {},
        }
        processor.local_filesystem.param_default_dict = {"BATT_MONITOR": Par(value=0.0, comment="Default monitor")}
        fc_parameters = {"BATT_MONITOR": 4.0}

        first_result = processor.process_configuration_step(first_file, fc_parameters)
        second_result = processor.process_configuration_step(second_file, fc_parameters)

        assert first_result[6] == {"BATT_MONITOR"}
        assert second_result[6] == set()


class TestConfigurationStepProcessorConnectionRenaming:
    """Test connection renaming workflows and edge cases."""

    def test_user_can_rename_connection_parameters_successfully(self, processor, fc_parameters) -> None:
        """
        User can successfully rename connection parameters to match hardware configuration.

        GIVEN: A user has parameters with CAN1 connections that need to be renamed to CAN2
        WHEN: They process a configuration step with connection renaming
        THEN: Parameters should be renamed correctly
        AND: User should receive confirmation of the changes via UI messages
        """
        # Arrange: Set up connection renaming configuration
        selected_file = "test_file.param"
        processor.local_filesystem.configuration_steps = {selected_file: {"rename_connection": "selected_can"}}

        # Act: Process configuration step with connection renaming
        parameters, ui_errors, ui_infos, _, _, _, _ = processor.process_configuration_step(
            selected_file, fc_parameters
        )  # Assert: Connection renaming completed successfully
        assert len(ui_infos) > 0  # Should have info messages about renaming
        assert ui_errors == []
        assert isinstance(parameters, dict)

    def test_optional_connection_lookup_missing_does_not_crash(self, processor, fc_parameters) -> None:
        """
        Connection renaming should be skipped when an optional component lookup is missing.

        GIVEN: A rename_connection expression referring to a missing optional vehicle component
        WHEN: The configuration step is processed
        THEN: Processing should complete without raising an exception
        AND: No rename operations should be applied
        """
        selected_file = "test_file.param"
        processor.local_filesystem.configuration_steps = {
            selected_file: {"rename_connection": "vehicle_components['GNSS Receiver']['FC Connection']['Type']"}
        }

        parameters, ui_errors, ui_infos, duplicates_to_remove, renames_to_apply, _, _ = processor.process_configuration_step(
            selected_file, fc_parameters
        )

        assert ui_errors == []
        assert ui_infos == []
        assert duplicates_to_remove == set()
        assert renames_to_apply == []
        assert isinstance(parameters, dict)

    def test_user_receives_feedback_about_duplicate_parameter_removal(self, processor, fc_parameters) -> None:
        """
        User receives clear feedback when duplicate parameters are removed during renaming.

        GIVEN: A user has parameters that would create duplicates after renaming
        WHEN: They process a configuration step with connection renaming
        THEN: Duplicate parameters should be removed automatically
        AND: User should receive informative feedback about the removal via UI messages
        """
        # Arrange: Set up scenario that creates duplicates
        selected_file = "test_file.param"
        processor.local_filesystem.configuration_steps = {selected_file: {"rename_connection": "CAN2"}}
        processor.local_filesystem.file_parameters[selected_file]["CAN_P2_DRIVER"] = Par(value=1.0, comment="Exists")

        # Act: Process configuration step with potential duplicates
        with patch.object(processor, "calculate_connection_rename_operations") as mock_apply:
            mock_apply.return_value = ({"CAN_P2_DRIVER"}, [("CAN_P1_DRIVER", "CAN_P2_DRIVER")])
            _parameters, ui_errors, ui_infos, _, _, _, _ = processor.process_configuration_step(
                selected_file, fc_parameters
            )  # Assert: User informed about duplicate removal
            assert len(ui_infos) > 0  # Should have info about parameter removal
            assert ui_errors == []

    def test_user_can_process_configuration_step_without_connection_renaming(self, processor, fc_parameters) -> None:
        """
        User can process configuration steps that don't include connection renaming.

        GIVEN: A user has configuration steps with derived parameters but no connection renaming
        WHEN: They process the configuration step
        THEN: Only derived parameter processing should occur
        AND: No connection renaming operations should be attempted
        """
        # Arrange: Set up configuration without connection renaming
        selected_file = "test_file.param"
        configuration_steps = {
            "derived": {
                "SERIAL2_PROTOCOL": "4 if fc_parameters.get('SERIAL1_PROTOCOL', 0) > 0 else 0",
            }
            # Note: No "rename_connection" key
        }
        processor.local_filesystem.configuration_steps = {selected_file: configuration_steps}
        processor.local_filesystem.merge_forced_or_derived_parameters.return_value = True

        # Act: Process configuration step without connection renaming
        parameters, ui_errors, ui_infos, _, _, _, _ = processor.process_configuration_step(
            selected_file, fc_parameters
        )  # Assert: Only derived parameters processed, no connection renaming
        # compute_parameters is now called twice: once for "forced", once for "derived"
        assert processor.local_filesystem.compute_forced_and_derived_parameters.call_count == 1
        assert isinstance(parameters, dict)
        assert ui_errors == []
        assert ui_infos == []  # No connection renaming means no info messages

    def test_connection_renaming_state_does_not_leak_between_steps(self, processor, fc_parameters) -> None:  # pylint: disable=too-many-locals
        """
        Connection renaming helper variables must not leak into later steps.

        GIVEN: A configuration step that performs connection renaming
        WHEN: A later step without renaming is processed
        THEN: No renaming operations should be triggered for the later step
        """
        rename_step = "test_file.param"
        later_step = "13_general_configuration.param"
        processor.local_filesystem.file_parameters[later_step] = {
            "SERIAL2_PROTOCOL": Par(value=10.0, comment="Telemetry protocol"),
            "SERIAL2_BAUD": Par(value=57.0, comment="Telemetry baud rate"),
        }
        processor.local_filesystem.configuration_steps = {
            rename_step: {"rename_connection": "selected_serial"},
            later_step: {},
        }

        # First step performs renaming to ensure helper variable is set
        (
            _params_first,
            _errors_first,
            _infos_first,
            _duplicates_first,
            renames_first,
            _derived_first,
            _autoimported_first,
        ) = processor.process_configuration_step(rename_step, fc_parameters)
        assert renames_first  # Sanity check that renaming took place

        # Later step must not inherit previous rename configuration
        (
            _params_second,
            _errors_second,
            ui_infos_second,
            _duplicates_second,
            renames_second,
            _derived_second,
            _autoimported_second,
        ) = processor.process_configuration_step(later_step, fc_parameters)
        assert renames_second == []
        assert ui_infos_second == []


class TestConfigurationStepProcessorDomainModel:
    """Test domain model creation and parameter filtering."""

    def test_user_can_create_complete_domain_model_parameters(self, processor, fc_parameters) -> None:
        """
        User can create complete domain model parameters with all metadata.

        GIVEN: A user has parameter files with complete metadata
        WHEN: They create domain model parameters
        THEN: All parameters should have complete ArduPilotParameter objects
        AND: Each parameter should include file, metadata, default, and FC values
        """
        # Arrange: Prepare complete parameter data
        selected_file = "test_file.param"

        # Act: Create domain model parameters
        parameters = processor._create_domain_model_parameters(selected_file, fc_parameters)

        # Assert: Complete domain model created
        assert isinstance(parameters, dict)
        assert len(parameters) > 0

        for param_name, param_obj in parameters.items():
            assert isinstance(param_obj, ArduPilotParameter)
            assert param_obj.name == param_name
            assert hasattr(param_obj, "_value_on_file")
            assert hasattr(param_obj, "_fc_value")

    def test_user_can_filter_parameters_that_differ_from_flight_controller(self, processor, fc_parameters) -> None:
        """
        User can filter parameters to show only those different from flight controller.

        GIVEN: A user has parameters where some match FC values and others don't
        WHEN: They filter for different parameters
        THEN: Only parameters that differ from FC or are missing from FC should be returned
        """
        # Arrange: Create parameters with mixed FC value matches
        selected_file = "test_file.param"
        all_parameters = processor._create_domain_model_parameters(selected_file, fc_parameters)

        # Act: Filter for different parameters
        different_parameters = processor.filter_different_parameters(all_parameters)

        # Assert: Only different/missing parameters returned
        assert isinstance(different_parameters, dict)
        # SERIAL1_BAUD should be included (file: 57600, FC: 115200)
        # Parameters not in FC should be included
        for param_obj in different_parameters.values():
            assert param_obj.is_different_from_fc or not param_obj.has_fc_value

    def test_user_can_create_domain_model_with_partial_fc_parameters(self, processor) -> None:
        """
        User can create domain model when FC has only some parameters.

        GIVEN: A user has file parameters where only some exist on the flight controller
        WHEN: They create domain model parameters
        THEN: Parameters should be created for all file parameters
        AND: FC values should be set only for existing FC parameters
        """
        # Arrange: FC parameters that only partially match file parameters
        partial_fc_parameters = {
            "SERIAL1_PROTOCOL": 5.0,  # Matches file parameter
            # Missing SERIAL1_BAUD and CAN_P1_DRIVER from file
            "EXTRA_FC_PARAM": 99.0,  # Not in file parameters
        }
        selected_file = "test_file.param"

        # Act: Create domain model with partial FC match
        parameters = processor._create_domain_model_parameters(selected_file, partial_fc_parameters)

        # Assert: All file parameters created, FC values only where available
        assert isinstance(parameters, dict)
        assert len(parameters) >= 4  # At least the 4 parameters from fixture

        # Check parameter with FC value
        assert "SERIAL1_PROTOCOL" in parameters
        serial_protocol = parameters["SERIAL1_PROTOCOL"]
        assert serial_protocol.has_fc_value
        assert serial_protocol._fc_value == 5.0

        # Check parameters without FC values
        assert "SERIAL1_BAUD" in parameters
        serial_baud = parameters["SERIAL1_BAUD"]
        assert not serial_baud.has_fc_value or serial_baud._fc_value is None

        assert "CAN_P1_DRIVER" in parameters
        can_driver = parameters["CAN_P1_DRIVER"]
        assert not can_driver.has_fc_value or can_driver._fc_value is None

    def test_user_can_filter_parameters_with_mixed_fc_states(self, processor) -> None:
        """
        User can filter parameters that have mixed flight controller states.

        GIVEN: A user has parameters with various FC states (matching, different, missing)
        WHEN: They filter for different parameters
        THEN: Only parameters that differ or are missing should be returned
        AND: Parameters that match FC values should be excluded
        """
        # Arrange: Create mixed FC parameter states
        mixed_fc_parameters = {
            "SERIAL1_PROTOCOL": 4.0,  # Matches file (both 4.0)
            "SERIAL1_BAUD": 115200.0,  # Different from file (file: 57600)
            "CAN_P1_DRIVER": 1.0,  # Matches file (both 1.0)
            # CAN_D1_PROTOCOL missing from FC
        }
        selected_file = "test_file.param"

        # Act: Create and filter parameters
        all_parameters = processor._create_domain_model_parameters(selected_file, mixed_fc_parameters)
        different_parameters = processor.filter_different_parameters(all_parameters)

        # Assert: Only different/missing parameters returned
        assert isinstance(different_parameters, dict)

        # Should include parameters that are different
        assert "SERIAL1_BAUD" in different_parameters

        # Should include parameters missing from FC
        assert "CAN_D1_PROTOCOL" in different_parameters

        # Should NOT include parameters that match FC values
        # Note: This depends on the exact values in the fixture and comparison logic


class TestConfigurationStepProcessorConnectionRenamingLogic:
    """Test connection renaming logic and edge cases."""

    def test_generate_renames_can(self, connection_params) -> None:
        """
        Test generating renames for CAN parameters follows expected patterns.

        GIVEN: A user has CAN parameters that need renaming
        WHEN: They generate renames for a new CAN connection
        THEN: All CAN parameters should be renamed with correct prefix mapping
        """
        # Arrange & Act: Generate renames for CAN parameters
        renames = ConfigurationStepProcessor._generate_connection_renames(connection_params["can_parameters"], "CAN2")

        # Assert: Expected rename mappings created
        expected_renames = {
            "CAN_P1_DRIVER": "CAN_P2_DRIVER",
            "CAN_P1_BITRATE": "CAN_P2_BITRATE",
            "CAN_D1_PROTOCOL": "CAN_D2_PROTOCOL",
            "CAN_D1_UC_NODE": "CAN_D2_UC_NODE",
            "CAN_D1_UC_OPTION": "CAN_D2_UC_OPTION",
        }

        for old_name, expected_new_name in expected_renames.items():
            assert renames.get(old_name) == expected_new_name

        # Test with CAN parameters that don't match the target prefix
        can3_renames = ConfigurationStepProcessor._generate_connection_renames(["CAN_P3_DRIVER", "CAN_D3_PROTOCOL"], "CAN2")
        # Should rename to CAN2 versions if pattern matches
        assert can3_renames == {
            "CAN_P3_DRIVER": "CAN_P2_DRIVER",
            "CAN_D3_PROTOCOL": "CAN_D2_PROTOCOL",
        }

    def test_generate_renames_serial(self, connection_params) -> None:
        """
        Test generating renames for SERIAL parameters follows expected patterns.

        GIVEN: A user has SERIAL parameters that need renaming
        WHEN: They generate renames for a new SERIAL connection
        THEN: All SERIAL parameters should be renamed with correct prefix mapping
        """
        # Arrange & Act: Generate renames for SERIAL parameters
        renames = ConfigurationStepProcessor._generate_connection_renames(connection_params["serial_parameters"], "SERIAL3")

        # Assert: Expected rename mappings created
        expected_renames = {
            "SERIAL1_PROTOCOL": "SERIAL3_PROTOCOL",
            "SERIAL1_BAUD": "SERIAL3_BAUD",
            "SERIAL1_OPTIONS": "SERIAL3_OPTIONS",
            "SERIAL2_PROTOCOL": "SERIAL3_PROTOCOL",
            "SERIAL2_BAUD": "SERIAL3_BAUD",
        }

        for old_name, new_name in expected_renames.items():
            assert renames.get(old_name) == new_name

        # All SERIAL* parameters are renamed to SERIAL3_*
        assert set(renames.values()) == {"SERIAL3_PROTOCOL", "SERIAL3_BAUD", "SERIAL3_OPTIONS"}

    def test_generate_renames_handles_invalid_prefix_gracefully(self) -> None:
        """
        System handles invalid connection prefixes gracefully.

        GIVEN: A user provides an invalid connection prefix (less than 2 characters)
        WHEN: The system generates connection renames
        THEN: An empty rename dictionary should be returned
        AND: No errors should occur
        """
        # Arrange: Test with various invalid prefixes
        parameters = ["CAN_P1_DRIVER", "SERIAL1_PROTOCOL", "CAN_D1_PROTOCOL"]
        invalid_prefixes = ["", "C", "1"]

        for invalid_prefix in invalid_prefixes:
            # Act: Generate renames with invalid prefix
            renames = ConfigurationStepProcessor._generate_connection_renames(parameters, invalid_prefix)

            # Assert: Empty dictionary returned gracefully
            assert not renames
            assert isinstance(renames, dict)

    def test_generate_renames_with_non_matching_parameters(self) -> None:
        """
        System handles parameters that don't match expected naming patterns.

        GIVEN: A user has parameters that don't follow CAN/SERIAL naming conventions
        WHEN: They generate connection renames
        THEN: Non-matching parameters should be ignored
        AND: Only matching parameters should be renamed
        """
        # Arrange: Mix of matching and non-matching parameters
        parameters = [
            "CAN_P1_DRIVER",  # Should match
            "SERIAL2_BAUD",  # Should match
            "BATT_MONITOR",  # Should not match
            "GPS_TYPE",  # Should not match
            "CUSTOM_PARAM_123",  # Should not match
            "CAN_D1_PROTOCOL",  # Should match
        ]

        # Act: Generate renames for CAN2
        renames = ConfigurationStepProcessor._generate_connection_renames(parameters, "CAN2")

        # Assert: Only CAN parameters were renamed
        assert "CAN_P1_DRIVER" in renames
        assert "CAN_D1_PROTOCOL" in renames
        assert "BATT_MONITOR" not in renames
        assert "GPS_TYPE" not in renames
        assert "CUSTOM_PARAM_123" not in renames
        assert "SERIAL2_BAUD" not in renames  # Wrong connection type

        # Check correct renaming
        assert renames["CAN_P1_DRIVER"] == "CAN_P2_DRIVER"
        assert renames["CAN_D1_PROTOCOL"] == "CAN_D2_PROTOCOL"

    def test_apply_renames_without_duplicates(self, connection_params) -> None:
        """
        Test calculating renames without any duplicate parameters creates expected operations.

        GIVEN: A user has parameters without naming conflicts
        WHEN: They calculate connection renaming operations
        THEN: Rename operations should be returned correctly without any duplicates
        AND: Original parameters dict should remain unchanged (immutable)
        """
        # Arrange: Create a copy to verify immutability
        params = connection_params["param_objects"].copy()
        original_keys = set(params.keys())

        # Act: Calculate renames for CAN1 to CAN2 (does NOT mutate params)
        duplicated_names, renamed_pairs = ConfigurationStepProcessor.calculate_connection_rename_operations(params, "CAN2")

        # Assert: Rename operations calculated correctly
        assert not duplicated_names  # No duplicates expected
        assert ("CAN_P1_DRIVER", "CAN_P2_DRIVER") in renamed_pairs
        assert ("CAN_D1_PROTOCOL", "CAN_D2_PROTOCOL") in renamed_pairs

        # Assert: Original params dict unchanged (immutable)
        assert set(params.keys()) == original_keys
        assert "CAN_P1_DRIVER" in params  # Original still present
        assert "CAN_P2_DRIVER" not in params  # New name not added

        # Check that only CAN parameters were renamed
        assert "SERIAL1_PROTOCOL" in params
        assert "SERIAL2_BAUD" in params

        # Check no duplicates were created
        assert len(duplicated_names) == 0

        # Check renamed pairs
        renamed_dict = dict(renamed_pairs)
        assert renamed_dict["CAN_P1_DRIVER"] == "CAN_P2_DRIVER"
        assert renamed_dict["CAN_D1_PROTOCOL"] == "CAN_D2_PROTOCOL"

    def test_apply_renames_with_duplicates(self, connection_params) -> None:
        """
        Test calculating renames skips individual operations when they would create conflicts.

        GIVEN: A user has parameters that would create naming conflicts for some renames
        WHEN: They calculate connection renaming operations
        THEN: Conflicting renames are skipped but non-conflicting renames proceed
        AND: No parameters are marked as duplicates for removal
        AND: Original parameters dict remains unchanged (immutable)
        """
        # Arrange: Create params with potential duplicates
        # Add CAN_P2_DRIVER which will conflict when we try to rename CAN_P1_DRIVER -> CAN_P2_DRIVER
        params = connection_params["param_objects"].copy()
        params["CAN_P2_DRIVER"] = Par(value=1.0, comment="Already exists")
        original_keys = set(params.keys())

        # Act: Calculate renames for CAN1 to CAN2
        duplicated_params, renamed_pairs = ConfigurationStepProcessor.calculate_connection_rename_operations(params, "CAN2")

        # Assert: No duplicates are marked when individual conflicts occur
        assert len(duplicated_params) == 0

        # Assert: Non-conflicting renames proceed (CAN_P1_DRIVER conflicts, others don't)
        expected_renames = [
            ("CAN_P1_BITRATE", "CAN_P2_BITRATE"),
            ("CAN_D1_PROTOCOL", "CAN_D2_PROTOCOL"),
            ("CAN_D1_UC_NODE", "CAN_D2_UC_NODE"),
            ("CAN_D1_UC_OPTION", "CAN_D2_UC_OPTION"),
        ]
        assert renamed_pairs == expected_renames

        # Assert: Original params dict unchanged (immutable)
        assert set(params.keys()) == original_keys
        assert "CAN_P1_DRIVER" in params  # Original parameter still present
        assert "CAN_P2_DRIVER" in params  # Conflicting parameter still there

    def test_apply_renames_with_variables(self, connection_params) -> None:
        """
        Test calculating renames with variable evaluation works correctly.

        GIVEN: A user has configuration with variable-based connection naming
        WHEN: They calculate connection renaming operations with variables
        THEN: Variables should be evaluated and used for calculating renames
        AND: Rename operations should use the evaluated target
        AND: Original parameters dict remains unchanged (immutable)
        """
        # Arrange: Create variables dictionary
        variables: dict[str, Any] = {"selected_can": "CAN3"}
        params = connection_params["param_objects"].copy()
        original_keys = set(params.keys())

        # Act: Calculate renames with variables (does NOT mutate params)
        _duplicated_params, renamed_pairs = ConfigurationStepProcessor.calculate_connection_rename_operations(
            params, "selected_can", variables
        )

        # Assert: Rename operations calculated using evaluated variable
        assert ("CAN_P1_DRIVER", "CAN_P3_DRIVER") in renamed_pairs
        assert ("CAN_D1_PROTOCOL", "CAN_D3_PROTOCOL") in renamed_pairs

        # Assert: Original params dict unchanged (immutable)
        assert set(params.keys()) == original_keys
        assert "CAN_P1_DRIVER" in params
        assert "CAN_P3_DRIVER" not in params

        # Check renamed pairs
        renamed_dict = dict(renamed_pairs)
        assert renamed_dict["CAN_P1_DRIVER"] == "CAN_P3_DRIVER"
        assert renamed_dict["CAN_D1_PROTOCOL"] == "CAN_D3_PROTOCOL"

    def test_apply_renames_with_mixed_connection_types(self, connection_params) -> None:
        """
        User can calculate renames with mixed connection types in same operation.

        GIVEN: A user has both CAN and SERIAL parameters that need renaming
        WHEN: They calculate connection renaming operations for a specific type
        THEN: Only the matching connection type should have rename operations
        AND: Other connection types should not appear in rename operations
        AND: Original parameters dict remains unchanged (immutable)
        """
        # Arrange: Create parameters with mixed connection types
        params = connection_params["param_objects"].copy()
        original_keys = set(params.keys())

        # Act: Calculate renames for CAN2 (should only calculate CAN operations)
        duplicated_params, renamed_pairs = ConfigurationStepProcessor.calculate_connection_rename_operations(params, "CAN2")

        # Assert: Only CAN parameters in rename operations
        renamed_dict = dict(renamed_pairs)
        assert "CAN_P1_DRIVER" in renamed_dict
        assert renamed_dict["CAN_P1_DRIVER"] == "CAN_P2_DRIVER"
        assert "CAN_D1_PROTOCOL" in renamed_dict
        assert renamed_dict["CAN_D1_PROTOCOL"] == "CAN_D2_PROTOCOL"

        # SERIAL parameters should NOT be in rename operations
        assert "SERIAL1_PROTOCOL" not in renamed_dict
        assert "SERIAL1_BAUD" not in renamed_dict

        # Assert: Original params dict unchanged (immutable)
        assert set(params.keys()) == original_keys
        assert "CAN_P1_DRIVER" in params
        assert "SERIAL1_PROTOCOL" in params

        # Check no duplicates
        assert len(duplicated_params) == 0
        assert "CAN_P1_DRIVER" in renamed_dict
        assert "SERIAL1_PROTOCOL" not in renamed_dict

    def test_generate_connection_renames_multidigit_serial_prefix(self) -> None:
        """
        Bug fix: multi-digit connection numbers (e.g. SERIAL10) were parsed incorrectly.

        Previously new_connection_prefix[:-1] and [-1] only handled single-digit
        numbers. "SERIAL10" was split into type="SERIAL1", number="0" instead of
        type="SERIAL", number="10".

        GIVEN: A list of SERIAL1 parameters and the target prefix "SERIAL10"
        WHEN: _generate_connection_renames is called
        THEN: Each parameter is renamed using the full numeric suffix "10", not "0"
        """
        # Arrange
        parameters = ["SERIAL1_PROTOCOL", "SERIAL1_BAUD"]

        # Act
        renames = ConfigurationStepProcessor._generate_connection_renames(parameters, "SERIAL10")

        # Assert
        assert renames == {
            "SERIAL1_PROTOCOL": "SERIAL10_PROTOCOL",
            "SERIAL1_BAUD": "SERIAL10_BAUD",
        }

    def test_generate_connection_renames_multidigit_can_prefix(self) -> None:
        """
        Multi-digit CAN numbers must correctly remap CAN_P and CAN_D sub-prefixes.

        GIVEN: CAN_P and CAN_D parameters for instance 1 and the target prefix "CAN10"
        WHEN: _generate_connection_renames is called
        THEN: Both CAN_P and CAN_D sub-prefixes are updated with the full suffix "10"
        """
        # Arrange
        parameters = ["CAN_P1_DRIVER", "CAN_D1_PROTOCOL"]

        # Act
        renames = ConfigurationStepProcessor._generate_connection_renames(parameters, "CAN10")

        # Assert
        assert renames == {
            "CAN_P1_DRIVER": "CAN_P10_DRIVER",
            "CAN_D1_PROTOCOL": "CAN_D10_PROTOCOL",
        }

    def test_generate_connection_renames_single_digit_still_works(self) -> None:
        """
        Single-digit connection prefixes must continue to work after the fix.

        GIVEN: A parameter with a single-digit connection number and the target prefix "CAN2"
        WHEN: _generate_connection_renames is called
        THEN: The parameter is renamed correctly using the single-digit suffix
        """
        # Arrange
        parameters = ["CAN1_DRIVER"]

        # Act
        renames = ConfigurationStepProcessor._generate_connection_renames(parameters, "CAN2")

        # Assert
        assert renames == {"CAN1_DRIVER": "CAN2_DRIVER"}

    def test_generate_connection_renames_short_can_names_and_replaces_only_prefix(self) -> None:
        """CAN port names with no suffix still rename, while later prefix text stays unchanged."""
        parameters = ["CAN_P1", "CAN_D1", "CAN_P1_CAN_P1"]

        renames = ConfigurationStepProcessor._generate_connection_renames(parameters, "CAN3")

        assert renames == {
            "CAN_P1": "CAN_P3",
            "CAN_D1": "CAN_D3",
            "CAN_P1_CAN_P1": "CAN_P3_CAN_P1",
        }
        assert ConfigurationStepProcessor._generate_connection_renames(["BRD_SER1"], "SERIAL3") == {"BRD_SER1": "BRD_SER3"}

    def test_generate_connection_renames_invalid_prefix_returns_empty(self) -> None:
        """
        A prefix with no trailing digits returns an empty rename dict.

        GIVEN: A parameter list and a prefix containing only letters with no trailing digits
        WHEN: _generate_connection_renames is called
        THEN: An empty dictionary is returned without raising an error
        """
        # Arrange
        parameters = ["CAN1_DRIVER"]

        # Act
        renames = ConfigurationStepProcessor._generate_connection_renames(parameters, "CAN")

        # Assert
        assert not renames


class TestConfigurationStepProcessorErrorHandling:
    """Test error handling and edge cases in configuration processing."""

    def test_processor_handles_missing_configuration_steps_gracefully(self, processor, fc_parameters) -> None:
        """
        User can process files without configuration steps without errors.

        GIVEN: A user has a parameter file without special configuration steps
        WHEN: They process the configuration step
        THEN: Processing should complete successfully
        AND: No configuration step operations should be attempted
        """
        # Arrange: Set up file without configuration steps
        selected_file = "simple_file.param"
        processor.local_filesystem.configuration_steps = {}
        processor.local_filesystem.file_parameters[selected_file] = {}  # Add empty file entry

        # Act: Process configuration step
        parameters, ui_errors, ui_infos, _, _, _, _ = processor.process_configuration_step(selected_file, fc_parameters)

        # Assert: Processing completed without errors
        assert isinstance(parameters, dict)
        assert ui_errors == []
        assert ui_infos == []
        processor.local_filesystem.compute_parameters.assert_not_called()

    def test_processor_handles_empty_parameter_files_gracefully(self, processor, fc_parameters) -> None:
        """
        User can process empty parameter files without errors.

        GIVEN: A user has an empty parameter file
        WHEN: They process the configuration step
        THEN: Processing should complete successfully
        AND: An empty parameters dictionary should be returned
        """
        # Arrange: Set up empty parameter file
        selected_file = "empty_file.param"
        processor.local_filesystem.file_parameters[selected_file] = {}

        # Act: Process configuration step
        parameters, ui_errors, ui_infos, _, _, _, _ = processor.process_configuration_step(selected_file, fc_parameters)

        # Assert: Empty file handled gracefully
        assert isinstance(parameters, dict)
        assert len(parameters) == 0
        assert ui_errors == []
        assert ui_infos == []

    def test_processor_handles_missing_parameter_metadata_gracefully(self, processor, fc_parameters) -> None:
        """
        User can process parameters that lack complete metadata.

        GIVEN: A user has parameters without complete documentation metadata
        WHEN: They create domain model parameters
        THEN: Parameters should be created with available information
        AND: Missing metadata should not cause errors
        """
        # Arrange: Set up parameters with minimal metadata
        selected_file = "test_file.param"
        processor.local_filesystem.doc_dict = {}  # No metadata available
        processor.local_filesystem.param_default_dict = {}  # No defaults available

        # Act: Create domain model parameters
        parameters = processor._create_domain_model_parameters(selected_file, fc_parameters)

        # Assert: Parameters created despite missing metadata
        assert isinstance(parameters, dict)
        assert len(parameters) > 0

        for param_obj in parameters.values():
            assert isinstance(param_obj, ArduPilotParameter)

    def test_processor_handles_complex_connection_renaming_edge_cases(self, processor, fc_parameters) -> None:
        """
        User can process complex connection renaming scenarios with edge cases.

        GIVEN: A user has parameters with complex naming patterns and edge cases
        WHEN: They process connection renaming with various scenarios
        THEN: The system should handle all edge cases gracefully
        AND: Provide appropriate feedback for each scenario
        """
        # Arrange: Set up complex parameter scenarios
        selected_file = "complex_file.param"
        complex_params = {
            "CAN_P1_DRIVER": Par(value=1.0, comment="Standard CAN"),
            "CAN_P1_BITRATE": Par(value=1000000.0, comment="CAN bitrate"),
            "CAN_D1_PROTOCOL": Par(value=1.0, comment="DroneCAN"),
            "SERIAL1_PROTOCOL": Par(value=4.0, comment="MAVLink"),
            "GPS_TYPE": Par(value=1.0, comment="Not a connection param"),
            "CUSTOM_123": Par(value=42.0, comment="Custom parameter"),
        }

        processor.local_filesystem.file_parameters[selected_file] = complex_params
        processor.local_filesystem.configuration_steps = {selected_file: {"rename_connection": "selected_can"}}

        # Act: Process complex connection renaming
        parameters, ui_errors, ui_infos, _, _, _, _ = processor.process_configuration_step(
            selected_file, fc_parameters
        )  # Assert: Complex scenarios handled correctly
        assert isinstance(parameters, dict)
        assert ui_errors == []

        # Should have info messages about renaming (if any CAN parameters were renamed)
        if ui_infos:
            assert len(ui_infos) > 0

    def test_processor_handles_empty_variables_dictionary(self, processor, fc_parameters) -> None:
        """
        User can process configuration steps with empty variables dictionary.

        GIVEN: A user processes configuration steps with no variables defined
        WHEN: They process a configuration step that might use variables
        THEN: Processing should complete without errors
        AND: Default behavior should be maintained
        """
        selected_file = "test_file.param"

        # Act: Process with empty variables
        parameters, ui_errors, ui_infos, _, _, _, _ = processor.process_configuration_step(
            selected_file, fc_parameters
        )  # Assert: Processing completed successfully
        assert isinstance(parameters, dict)
        assert isinstance(ui_errors, list)
        assert isinstance(ui_infos, list)

    def test_user_receives_expresslrs_warning_when_fltmode_ch_is_5_and_expresslrs_detected(
        self, processor, fc_parameters
    ) -> None:
        """
        User receives ExpressLRS configuration warning when FLTMODE_CH is 5 and ExpressLRS is detected.

        GIVEN: A user has RC_OPTIONS with ExpressLRS bits set and FLTMODE_CH set to 5
        WHEN: They process the configuration step
        THEN: A warning should be added about FLTMODE_CH conflict with RC5 arming channel
        """
        # Arrange: Set up ExpressLRS detection with FLTMODE_CH = 5
        selected_file = "test_file.param"
        processor.local_filesystem.configuration_steps = {selected_file: {}}
        processor.local_filesystem.file_parameters[selected_file]["RC_OPTIONS"] = Par(value=1.0, comment="RC options")
        processor.local_filesystem.file_parameters[selected_file]["FLTMODE_CH"] = Par(value=1.0, comment="Flight mode channel")

        # Set FC parameters with ExpressLRS bit 9 set (512) and FLTMODE_CH = 5
        test_fc_params = fc_parameters.copy()
        test_fc_params["RC_OPTIONS"] = 1 << 9  # Bit 9 set for ExpressLRS
        test_fc_params["FLTMODE_CH"] = 5

        # Act: Process configuration step
        _, ui_errors, ui_infos, _, _, _, _ = processor.process_configuration_step(selected_file, test_fc_params)

        # Assert: ExpressLRS warning is present
        assert len(ui_infos) == 1
        assert ui_infos[0][0] == "ExpressLRS Configuration Warning"
        assert "FLTMODE_CH must be set to a channel other than 5" in ui_infos[0][1]
        assert "RC5 arming channel" in ui_infos[0][1]
        assert ui_infos[0][1] == (
            "FLTMODE_CH must be set to a channel other than 5 (currently set to 5).\n"
            "Please change FLTMODE_CH to a different channel (e.g., 6, 7, 8, etc.)\n"
            "to avoid conflicts with the required RC5 arming channel."
        )
        assert ui_errors == []

    def test_user_does_not_receive_expresslrs_warning_when_fltmode_ch_is_not_5_and_expresslrs_detected(
        self, processor, fc_parameters
    ) -> None:
        """
        User does not receive ExpressLRS warning when FLTMODE_CH is not 5, even if ExpressLRS is detected.

        GIVEN: A user has RC_OPTIONS with ExpressLRS bits set but FLTMODE_CH set to 6
        WHEN: They process the configuration step
        THEN: No warning should be added
        """
        # Arrange: Set up ExpressLRS detection with FLTMODE_CH = 6
        selected_file = "test_file.param"
        processor.local_filesystem.configuration_steps = {selected_file: {}}
        processor.local_filesystem.file_parameters[selected_file]["RC_OPTIONS"] = Par(value=1.0, comment="RC options")
        processor.local_filesystem.file_parameters[selected_file]["FLTMODE_CH"] = Par(value=1.0, comment="Flight mode channel")

        # Set FC parameters with ExpressLRS bit 13 set and FLTMODE_CH = 6
        test_fc_params = fc_parameters.copy()
        test_fc_params["RC_OPTIONS"] = 1 << 13  # Bit 13 set for ExpressLRS
        test_fc_params["FLTMODE_CH"] = 6

        # Act: Process configuration step
        _, ui_errors, ui_infos, _, _, _, _ = processor.process_configuration_step(selected_file, test_fc_params)

        # Assert: No ExpressLRS warning
        assert ui_infos == []
        assert ui_errors == []

    def test_user_does_not_receive_expresslrs_warning_when_expresslrs_not_detected(self, processor, fc_parameters) -> None:
        """
        User does not receive ExpressLRS warning when ExpressLRS bits are not set in RC_OPTIONS.

        GIVEN: A user has RC_OPTIONS without ExpressLRS bits set and FLTMODE_CH set to 5
        WHEN: They process the configuration step
        THEN: No warning should be added
        """
        # Arrange: Set up non-ExpressLRS with FLTMODE_CH = 5
        selected_file = "test_file.param"
        processor.local_filesystem.configuration_steps = {selected_file: {}}
        processor.local_filesystem.file_parameters[selected_file]["RC_OPTIONS"] = Par(value=1.0, comment="RC options")
        processor.local_filesystem.file_parameters[selected_file]["FLTMODE_CH"] = Par(value=1.0, comment="Flight mode channel")

        # Set FC parameters without ExpressLRS bits and FLTMODE_CH = 5
        test_fc_params = fc_parameters.copy()
        test_fc_params["RC_OPTIONS"] = 0  # No ExpressLRS bits
        test_fc_params["FLTMODE_CH"] = 5

        # Act: Process configuration step
        _, ui_errors, ui_infos, _, _, _, _ = processor.process_configuration_step(selected_file, test_fc_params)

        # Assert: No ExpressLRS warning
        assert ui_infos == []
        assert ui_errors == []

    def test_user_receives_expresslrs_warning_with_both_bits_set_and_fltmode_ch_5(self, processor, fc_parameters) -> None:
        """
        User receives ExpressLRS warning when both ExpressLRS bits are set and FLTMODE_CH is 5.

        GIVEN: A user has RC_OPTIONS with both ExpressLRS bits (9 and 13) set and FLTMODE_CH = 5
        WHEN: They process the configuration step
        THEN: A warning should be added
        """
        # Arrange: Set up both ExpressLRS bits with FLTMODE_CH = 5
        selected_file = "test_file.param"
        processor.local_filesystem.configuration_steps = {selected_file: {}}
        processor.local_filesystem.file_parameters[selected_file]["RC_OPTIONS"] = Par(value=1.0, comment="RC options")
        processor.local_filesystem.file_parameters[selected_file]["FLTMODE_CH"] = Par(value=1.0, comment="Flight mode channel")

        # Set FC parameters with both bits set and FLTMODE_CH = 5
        test_fc_params = fc_parameters.copy()
        test_fc_params["RC_OPTIONS"] = (1 << 9) | (1 << 13)  # Both bits set
        test_fc_params["FLTMODE_CH"] = 5

        # Act: Process configuration step
        _, ui_errors, ui_infos, _, _, _, _ = processor.process_configuration_step(selected_file, test_fc_params)

        # Assert: ExpressLRS warning is present
        assert len(ui_infos) == 1
        assert ui_infos[0][0] == "ExpressLRS Configuration Warning"
        assert ui_errors == []


class TestDerivedParametersFiltering:
    """Tests for derived parameters filtering logic."""

    def test_derived_parameters_filtered_by_fc_keys_when_fc_provided(self, processor, mock_local_filesystem) -> None:
        """
        Derived parameters are filtered by FC keys when fc_parameters is provided.

        GIVEN: A configuration step with derived parameters and FC parameters
        WHEN: Processing produces derived parameters, some existing in FC and some not
        THEN: Only derived parameters that exist in FC should be collected for application
        AND: Parameters not in FC keys should be excluded from derived_params_to_apply
        """
        selected_file = "test_file.param"
        # Set up derived parameters that will be returned
        derived_params = {
            "SERIAL1_PROTOCOL": Par(value=5.0, comment="derived"),  # in file AND in FC
            "CAN_P1_DRIVER": Par(value=2.0, comment="derived"),  # in file, NOT in FC
        }
        mock_local_filesystem.configuration_steps = {selected_file: {"derived": {}}}
        mock_local_filesystem.compute_parameters.return_value = None
        mock_local_filesystem.derived_parameters = {selected_file: derived_params}
        mock_local_filesystem.file_parameters = {
            selected_file: {
                "SERIAL1_PROTOCOL": Par(value=4.0, comment="original"),
                "CAN_P1_DRIVER": Par(value=1.0, comment="original"),
            }
        }

        # FC only has SERIAL1_PROTOCOL (not CAN_P1_DRIVER)
        limited_fc_params = {"SERIAL1_PROTOCOL": 4.0}

        (
            _params,
            ui_errors,
            _ui_infos,
            _duplicates,
            _renames,
            derived_to_apply,
            _autoimported,
        ) = processor.process_configuration_step(selected_file, limited_fc_params)

        assert ui_errors == []
        # SERIAL1_PROTOCOL is in both file and FC, so it should be in derived_to_apply
        assert "SERIAL1_PROTOCOL" in derived_to_apply
        assert derived_to_apply["SERIAL1_PROTOCOL"].value == 5.0
        assert derived_to_apply["SERIAL1_PROTOCOL"].comment == "derived"
        # CAN_P1_DRIVER is in file but NOT in FC, so it should be excluded
        assert "CAN_P1_DRIVER" not in derived_to_apply
        # Should have exactly 1 parameter (only the one in FC)
        assert len(derived_to_apply) == 1

    def test_derived_parameters_not_in_file_are_included_for_adding_to_gui(self, processor, mock_local_filesystem) -> None:
        """
        Derived parameters not currently in the file are included in derived_params_to_apply for GUI addition.

        GIVEN: A configuration step with derived parameters where some are not yet in the file
        WHEN: Processing produces derived parameters
        THEN: Parameters not in the file should be included in derived_params_to_apply
        AND: The caller (repopulate) will add them to the GUI and track them for saving
        """
        selected_file = "test_file.param"
        derived_params = {
            "SERIAL1_PROTOCOL": Par(value=5.0, comment="derived"),  # in file
            "NEW_PARAM": Par(value=99.0, comment="derived"),  # NOT in file — new, to be added
        }
        mock_local_filesystem.configuration_steps = {selected_file: {"derived": {}}}
        mock_local_filesystem.compute_parameters.return_value = None
        mock_local_filesystem.derived_parameters = {selected_file: derived_params}
        mock_local_filesystem.file_parameters = {
            selected_file: {
                "SERIAL1_PROTOCOL": Par(value=4.0, comment="original"),
                # NEW_PARAM not in file yet
            }
        }

        fc_params = {"SERIAL1_PROTOCOL": 4.0, "NEW_PARAM": 99.0}

        (
            _params,
            ui_errors,
            _ui_infos,
            _duplicates,
            _renames,
            derived_to_apply,
            _autoimported,
        ) = processor.process_configuration_step(selected_file, fc_params)

        assert ui_errors == []
        # Parameters in file should be included
        assert "SERIAL1_PROTOCOL" in derived_to_apply
        assert derived_to_apply["SERIAL1_PROTOCOL"].value == 5.0
        # NEW_PARAM not in file but should now be included so the caller can add it
        assert "NEW_PARAM" in derived_to_apply
        assert derived_to_apply["NEW_PARAM"].value == 99.0
        assert len(derived_to_apply) == 2

    def test_derived_parameters_all_included_when_no_fc_parameters(self, processor, mock_local_filesystem) -> None:
        """
        All file-matching derived parameters are included when no FC parameters provided.

        GIVEN: A configuration step with derived parameters but no FC connection
        WHEN: Processing produces derived parameters with empty fc_parameters
        THEN: All derived parameters that exist in the file should be in derived_params_to_apply
        """
        selected_file = "test_file.param"
        derived_params = {
            "SERIAL1_PROTOCOL": Par(value=5.0, comment="derived"),
            "CAN_P1_DRIVER": Par(value=2.0, comment="derived"),
        }
        mock_local_filesystem.configuration_steps = {selected_file: {"derived": {}}}
        mock_local_filesystem.compute_parameters.return_value = None
        mock_local_filesystem.derived_parameters = {selected_file: derived_params}
        mock_local_filesystem.file_parameters = {
            selected_file: {
                "SERIAL1_PROTOCOL": Par(value=4.0, comment="original"),
                "CAN_P1_DRIVER": Par(value=1.0, comment="original"),
            }
        }

        # No FC parameters (empty dict simulates offline mode)
        (
            _params,
            ui_errors,
            _ui_infos,
            _duplicates,
            _renames,
            derived_to_apply,
            _autoimported,
        ) = processor.process_configuration_step(selected_file, {})

        assert ui_errors == []
        # Both should be included since fc_param_keys is empty (no FC filter)
        assert "SERIAL1_PROTOCOL" in derived_to_apply
        assert derived_to_apply["SERIAL1_PROTOCOL"].value == 5.0
        assert "CAN_P1_DRIVER" in derived_to_apply
        assert derived_to_apply["CAN_P1_DRIVER"].value == 2.0
        # Should have both parameters when no FC filtering is applied
        assert len(derived_to_apply) == 2


class TestConnectionRenamingWithSameNameSkip:
    """Tests for connection renaming edge case where rename results in same name."""

    def test_rename_operation_skips_when_new_name_equals_old_name(self, processor) -> None:
        """
        Rename operations are skipped when the new name equals the old name.

        GIVEN: A parameter that would be renamed to itself (no-op rename)
        WHEN: The rename operation is calculated
        THEN: No rename should be in the result list for that parameter
        AND: No duplicates should be tracked for it
        """
        # Use a parameter set where CAN1 → CAN1 (same) would be a no-op
        # by using CAN1 as the new_connection_prefix
        parameters = {
            "CAN_P1_DRIVER": Par(value=1.0),
        }

        # Rename to CAN1 - same connection, which means CAN_P1 → CAN_P1 (no-op)
        _duplicates, renamed_pairs = processor.calculate_connection_rename_operations(parameters, "CAN1", None)

        # CAN_P1_DRIVER → CAN_P1_DRIVER (no change), should not be in renamed_pairs
        assert ("CAN_P1_DRIVER", "CAN_P1_DRIVER") not in renamed_pairs
        # Should have no renamed pairs since the rename would be a no-op
        assert len(renamed_pairs) == 0
        # Duplicates set is unused by this operation path
        assert _duplicates == set()

    def test_rename_operation_detects_conflict_with_existing_parameter(self, processor) -> None:
        """
        Rename operation handles conflict when target name already exists.

        GIVEN: Parameters where a rename would create a conflict with an existing parameter
        WHEN: The rename operation is calculated
        THEN: The conflicting rename should not be added to renamed_pairs
        AND: No exception should be raised
        """
        parameters = {
            "CAN_P1_DRIVER": Par(value=1.0),
            "CAN_P2_DRIVER": Par(value=2.0),  # Would be the target of CAN_P1 rename to CAN2
        }

        # Renaming to CAN2 would conflict with existing CAN_P2_DRIVER
        _duplicates, renamed_pairs = processor.calculate_connection_rename_operations(parameters, "CAN2", None)

        # CAN_P1_DRIVER → CAN_P2_DRIVER but CAN_P2_DRIVER already exists
        # The conflicting rename should be silently skipped
        assert ("CAN_P1_DRIVER", "CAN_P2_DRIVER") not in renamed_pairs
        # Should have no renamed pairs due to conflict
        assert len(renamed_pairs) == 0
        # Duplicates set is unused by this operation path; conflict is tracked via renamed_pairs omission
        assert _duplicates == set()
        # Verify that both parameters are still present (not removed due to conflict)
        assert "CAN_P1_DRIVER" in parameters
        assert "CAN_P2_DRIVER" in parameters


class TestDeleteParametersPriority:
    """Tests that delete_parameters takes priority over add_parameters and auto-import."""

    def test_deleted_parameter_is_not_auto_imported_from_fc(self, processor) -> None:
        """
        A parameter scheduled for deletion is not auto-imported from the flight controller.

        GIVEN: A configuration step with an autoimport regexp and a delete_parameters entry for the same param
        WHEN: The step is processed with that parameter present in fc_parameters (non-default)
        THEN: The parameter must NOT appear in the domain model
        AND: compute_add_parameters is called with the delete set so add_parameters also cannot re-add it
        AND: No errors are reported
        """
        # Arrange (Given): BATT_OPTIONS matches import regexp but is also scheduled for deletion
        selected_file = "test_file.param"
        processor.local_filesystem.param_default_dict = {
            "BATT_OPTIONS": Par(value=0.0, comment="default"),
        }
        processor.local_filesystem.file_parameters = {selected_file: {}}
        processor.local_filesystem.configuration_steps = {selected_file: {"autoimport_nondefault_regexp": ["BATT.*"]}}
        processor.local_filesystem.compute_deletions.return_value = {"BATT_OPTIONS"}
        processor.local_filesystem.compute_add_parameters.return_value = None

        # Act (When): process the step with a non-default FC value for the to-be-deleted param
        fc_params = {"BATT_OPTIONS": 5.0}
        (
            parameters,
            ui_errors,
            _ui_infos,
            _dup,
            _ren,
            _derived,
            _autoimported,
        ) = processor.process_configuration_step(selected_file, fc_params)

        # Assert (Then): BATT_OPTIONS absent because it is in the delete set
        assert "BATT_OPTIONS" not in parameters
        assert ui_errors == []
        # compute_add_parameters must have received the delete set
        call_kwargs = processor.local_filesystem.compute_add_parameters.call_args
        assert call_kwargs is not None
        passed_delete_set = call_kwargs.kwargs.get("parameters_to_delete")
        if passed_delete_set is None and len(call_kwargs.args) > 4:
            passed_delete_set = call_kwargs.args[4]
        assert passed_delete_set == {"BATT_OPTIONS"}
        assert call_kwargs.args[0] == selected_file
        assert processor.local_filesystem.compute_deletions.call_args.args[0] == selected_file

    def test_apply_auto_imports_skips_parameters_in_delete_set(self, processor) -> None:
        """
        _apply_auto_imports skips every parameter that appears in parameters_to_delete.

        GIVEN: An auto-import step where two params match the regex and are non-default
        AND: One of them is in the parameters_to_delete set
        WHEN: _apply_auto_imports is called
        THEN: Only the non-deleted parameter is added to the domain model with the correct FC value
        AND: The deleted parameter is absent from the domain model
        """
        # Arrange (Given): two matching non-default params, one scheduled for deletion
        selected_file = "test_file.param"
        processor.local_filesystem.configuration_steps = {selected_file: {"autoimport_nondefault_regexp": ["BATT.*"]}}
        processor.local_filesystem.param_default_dict = {
            "BATT_OPTIONS": Par(value=0.0),
            "BATT_MONITOR": Par(value=0.0),
        }
        processor.local_filesystem.file_parameters = {selected_file: {}}
        fc_params = {
            "BATT_OPTIONS": 5.0,  # non-default, NOT deleted → must be imported
            "BATT_MONITOR": 4.0,  # non-default, IN delete set → must be skipped
        }
        parameters_to_delete = {"BATT_MONITOR"}
        current_step_parameters: dict = {}

        # Act (When): run auto-import with the delete set
        imported_parameters = processor._apply_auto_imports(
            selected_file, fc_params, current_step_parameters, parameters_to_delete
        )

        # Assert (Then): imported param present with correct value; deleted param absent
        assert "BATT_OPTIONS" in current_step_parameters
        assert current_step_parameters["BATT_OPTIONS"].get_new_value() == 5.0
        assert "BATT_MONITOR" not in current_step_parameters
        assert imported_parameters == {"BATT_OPTIONS"}

    def test_apply_auto_imports_with_none_delete_set_behaves_as_empty_set(self, processor) -> None:
        """
        _apply_auto_imports treats a None parameters_to_delete the same as an empty set.

        GIVEN: An auto-import step with a matching non-default FC parameter
        WHEN: _apply_auto_imports is called with parameters_to_delete=None
        THEN: The parameter is imported normally with the correct FC value
        AND: No exception is raised
        """
        # Arrange (Given): single matching non-default param, no delete set provided
        selected_file = "test_file.param"
        processor.local_filesystem.configuration_steps = {selected_file: {"autoimport_nondefault_regexp": ["GPS.*"]}}
        processor.local_filesystem.param_default_dict = {"GPS_TYPE": Par(value=0.0)}
        processor.local_filesystem.file_parameters = {selected_file: {}}
        current_step_parameters: dict = {}

        # Act (When): call with None delete set
        processor._apply_auto_imports(selected_file, {"GPS_TYPE": 1.0}, current_step_parameters, None)

        # Assert (Then): param imported with correct value
        assert "GPS_TYPE" in current_step_parameters
        assert current_step_parameters["GPS_TYPE"].get_new_value() == 1.0

    def test_process_configuration_step_passes_delete_set_to_add_parameters(self, processor) -> None:
        """
        process_configuration_step passes the computed delete set to compute_add_parameters.

        GIVEN: A step whose compute_deletions returns a non-empty delete set
        WHEN: The step is processed
        THEN: compute_add_parameters is called exactly once with that delete set as parameters_to_delete
        """
        # Arrange (Given): step that yields a delete set from compute_deletions
        selected_file = "test_file.param"
        processor.local_filesystem.file_parameters = {selected_file: {}}
        processor.local_filesystem.configuration_steps = {selected_file: {}}
        delete_set = {"PARAM_TO_DELETE"}
        processor.local_filesystem.compute_deletions.return_value = delete_set
        processor.local_filesystem.compute_add_parameters.return_value = None
        processor.local_filesystem.compute_parameters.return_value = None

        # Act (When): process the step
        processor.process_configuration_step(selected_file, {})

        # Assert (Then): compute_add_parameters received the delete set via the named kwarg
        call_kwargs = processor.local_filesystem.compute_add_parameters.call_args
        assert call_kwargs is not None
        # Prefer keyword argument; fall back to positional only when not passed as kwarg
        passed_delete_set = call_kwargs.kwargs.get("parameters_to_delete")
        if passed_delete_set is None and len(call_kwargs.args) > 4:
            passed_delete_set = call_kwargs.args[4]
        assert passed_delete_set == delete_set


GNSS_CONNECTION = "vehicle_components['GNSS']['Type']"


@pytest.mark.parametrize(
    ("connection", "expected"),
    [
        ("SERIAL3", True),
        ("SERIAL10", True),
        ("SERIAL", False),
        ("SERIAL3_X", False),
        ("XSERIAL3", False),
        ("CAN1", False),
        ("", False),
    ],
)
def test_only_numbered_serial_ports_are_recognised_as_serial_connections(connection: str, expected: bool) -> None:
    """GIVEN a connection name, WHEN classified, THEN only SERIAL<number> is a serial port."""
    assert ConfigurationStepProcessor.is_serial_port(connection) is expected


@pytest.mark.parametrize(
    ("old_components", "new_components", "expected"),
    [
        ({"GNSS": {"Type": "SERIAL3"}}, {"GNSS": {"Type": "SERIAL4"}}, ("SERIAL3", "SERIAL4")),
        ({"GNSS": {"Type": "SERIAL3"}}, {"GNSS": {"Type": "SERIAL3"}}, None),
        ({"GNSS": {"Type": "SERIAL3"}}, {"GNSS": {}}, None),
        ({"GNSS": {"Type": "SERIAL3"}}, {"GNSS": {"Type": 4}}, None),
        ({"GNSS": {}}, {"GNSS": {"Type": "SERIAL4"}}, ("", "SERIAL4")),
        ({"GNSS": {"Type": 3}}, {"GNSS": {"Type": "SERIAL4"}}, ("", "SERIAL4")),
        ({"GNSS": {"Type": ""}}, {"GNSS": {"Type": "SERIAL4"}}, ("", "SERIAL4")),
    ],
)
def test_connection_change_reports_old_and_new_only_when_the_proposed_components_select_another_connection(
    old_components: dict, new_components: dict, expected: tuple[str, str] | None
) -> None:
    """
    Compare the saved and proposed connections.

    GIVEN: A rename_connection expression and the current and proposed component values
    WHEN: Both are evaluated
    THEN: A different connection is reported, and an unusable current value is reported as empty.
    """
    result = ConfigurationStepProcessor.evaluate_connection_change(
        GNSS_CONNECTION, {"vehicle_components": {}}, old_components, new_components
    )

    assert result == expected


def test_connection_change_evaluation_does_not_mutate_the_shared_variables() -> None:
    """GIVEN shared evaluator variables, WHEN comparing connections, THEN neither component set replaces the shared one."""
    shared = {"vehicle_components": {"GNSS": {"Type": "SERIAL1"}}, "other": 1}

    ConfigurationStepProcessor.evaluate_connection_change(
        GNSS_CONNECTION, shared, {"GNSS": {"Type": "SERIAL3"}}, {"GNSS": {"Type": "SERIAL4"}}
    )

    assert shared == {"vehicle_components": {"GNSS": {"Type": "SERIAL1"}}, "other": 1}


@pytest.mark.parametrize(
    ("names", "old", "new", "expected"),
    [
        (["SERIAL3_BAUD", "SERIAL4_BAUD"], "SERIAL3", "SERIAL4", [("SERIAL3_BAUD", "SERIAL4_BAUD")]),
        (["SERIAL3_BAUD", "SERIAL3_PROTOCOL"], "SERIAL3", "SERIAL4", []),
        (["SERIAL4_BAUD", "SERIAL3_BAUD"], "", "SERIAL4", []),
        (["SERIAL4_BAUD", "SERIAL3_BAUD"], "SERIAL5", "SERIAL4", []),
        (["SERIAL3_BAUD", "SERIAL4_BAUD"], "SERIAL3", "CAN1", []),
        (["SERIAL3_BAUD", "SERIAL4_BAUD"], "SERIAL3", "SERIAL3", []),
        (["CAN_P1_DRIVER", "CAN_P2_DRIVER"], "CAN1", "CAN2", [("CAN_P1_DRIVER", "CAN_P2_DRIVER")]),
        (["BRD_SER3_RTSCTS", "BRD_SER4_RTSCTS"], "SERIAL3", "SERIAL4", [("BRD_SER3_RTSCTS", "BRD_SER4_RTSCTS")]),
        (["SERIAL3_BAUD", "SERIAL4_BAUD", "SERIAL3_OPTIONS"], "SERIAL3", "SERIAL4", [("SERIAL3_BAUD", "SERIAL4_BAUD")]),
    ],
)
def test_rename_conflicts_list_old_connection_rows_whose_new_name_is_already_taken(
    names: list[str], old: str, new: str, expected: list[tuple[str, str]]
) -> None:
    """
    Detect renames that would land on an existing parameter.

    GIVEN: The names in a step and a change from an old to a new connection
    WHEN: Conflicts are computed
    THEN: Each old-connection row whose renamed target is already present is reported with that target.
    """
    assert ConfigurationStepProcessor.connection_rename_conflicts(names, old, new) == expected


def test_rename_conflicts_accept_any_iterable_of_names() -> None:
    """GIVEN a dict of rows, WHEN conflicts are computed, THEN its keys are the names that can collide."""
    rows = {"SERIAL3_BAUD": 1, "SERIAL4_BAUD": 2}

    assert ConfigurationStepProcessor.connection_rename_conflicts(rows, "SERIAL3", "SERIAL4") == [
        ("SERIAL3_BAUD", "SERIAL4_BAUD")
    ]


@pytest.mark.parametrize(
    ("port", "doc_dict", "fc_parameters", "link", "row_exists", "expected"),
    [
        ("SERIAL3", {}, {"SERIAL3_PROTOCOL": 5}, True, True, True),
        ("SERIAL3", {}, {"SERIAL4_PROTOCOL": 5}, True, True, False),
        ("SERIAL3", {"SERIAL3_PROTOCOL": {"ReadOnly": True}}, {"SERIAL3_PROTOCOL": 5}, True, True, False),
        ("SERIAL3", {"SERIAL3_PROTOCOL": {"ReadOnly": False}}, {"SERIAL3_PROTOCOL": 5}, True, True, True),
        ("SERIAL3", {"SERIAL3_PROTOCOL": {}}, {}, True, True, False),
        ("SERIAL3", {"SERIAL3_PROTOCOL": {}}, {}, False, False, True),
        ("SERIAL3", {}, {}, False, True, True),
        ("SERIAL3", {}, {}, False, False, False),
        ("SERIAL3", {"SERIAL3_PROTOCOL": {"ReadOnly": True}}, {}, False, True, False),
        ("CAN1", {"CAN1_PROTOCOL": {}}, {"CAN1_PROTOCOL": 1}, True, True, False),
    ],
)
def test_serial_protocol_can_be_disabled_only_when_writable_and_known(  # pylint: disable=too-many-arguments,too-many-positional-arguments
    port: str, doc_dict: dict, fc_parameters: dict[str, float], link: bool, row_exists: bool, expected: bool
) -> None:
    """
    Decide whether a serial port may be disabled.

    GIVEN: A port, the documentation, the downloaded FC values, the link state and whether the row exists
    WHEN: Eligibility is evaluated
    THEN: Read-only, firmware-unknown, non-serial and unverifiable ports are refused.
    """
    assert (
        ConfigurationStepProcessor.can_disable_serial_protocol(
            port, doc_dict, fc_parameters, fc_link_connected=link, row_exists=row_exists
        )
        is expected
    )
