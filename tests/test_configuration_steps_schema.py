#!/usr/bin/env python3

"""
Validates all configuration_steps_*.json files against a JSON schema.

Finds all configuration_steps_*.json files in the project and its subdirectories, and validates them
against the JSON schema defined in "ardupilot_methodic_configurator/configuration_steps_schema.json".

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2024-2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

import fnmatch
import json
import os
import subprocess
from pathlib import Path
from unittest.mock import patch

import pytest
from jsonschema import ValidationError, exceptions, validate, validators

from ardupilot_methodic_configurator.backend_filesystem_configuration_steps import ConfigurationSteps
from ardupilot_methodic_configurator.data_model_par_dict import ParDict
from ardupilot_methodic_configurator.data_model_safe_evaluator import safe_evaluate

# Path to the schema file
SCHEMA_FILE_PATH = os.path.join("ardupilot_methodic_configurator", "configuration_steps_schema.json")

# Load the schema
with open(SCHEMA_FILE_PATH, encoding="utf-8") as schema_file:
    schema = json.load(schema_file)

# The template values are six-decimal exports of these gains applied to this learned hover-thrust
# fixture: 0.2 * 0.200263 -> 0.040053 and 0.1 * 0.200263 -> 0.020026.
PLANE_47_TEMPLATE_HOVER_THRUST = 0.200263


@pytest.mark.parametrize("vehicle", ["ArduCopter", "ArduPlane", "Heli", "Rover"])
@pytest.mark.parametrize("protocol", ["uBlox", "MAVLink", "MSP", "ExternalAHRS", "DroneCAN"])
def test_gnss_only_derives_gps_serial_protocol_on_the_selected_direct_port(vehicle: str, protocol: str) -> None:
    """
    Assign GPS mode only to the selected serial port of a direct receiver.

    GIVEN: The built-in GNSS configuration for a vehicle type
    WHEN: The user selects a receiver protocol and connection
    THEN: Only a directly connected GNSS receiver writes a serial protocol, and only on its selected port.
    """
    path = Path(__file__).parent.parent / "ardupilot_methodic_configurator" / f"configuration_steps_{vehicle}.json"
    steps = json.loads(path.read_text(encoding="utf-8"))["steps"]
    gnss_rules = next(step["derived_parameters"] for step in steps.values() if step.get("component") == "GNSS Receiver")

    ports = ("CAN1",) if protocol == "DroneCAN" else tuple(f"SERIAL{port}" for port in range(1, 10))
    for port in ports:
        variables = {"vehicle_components": {"GNSS Receiver": {"FC Connection": {"Type": port, "Protocol": protocol}}}}
        serial_protocols = {
            name: safe_evaluate(rule["New Value"], variables)
            for name, rule in gnss_rules.items()
            if name.startswith("SERIAL") and name.endswith("_PROTOCOL") and safe_evaluate(rule["if"], variables)
        }
        assert serial_protocols == ({f"{port}_PROTOCOL": 5} if protocol == "uBlox" else {})


def test_schema_validity() -> None:
    """Test that the schema itself is a valid JSON Schema document."""
    try:
        # Validate the schema against the JSON Schema meta-schema
        # This checks if our schema is a valid JSON Schema
        validators.validator_for(schema).check_schema(schema)
    except exceptions.SchemaError as e:
        pytest.fail(f"The schema file {SCHEMA_FILE_PATH} is not a valid JSON Schema: {e}")


def test_related_bin_messages_schema_rejects_malformed_entries() -> None:
    """Ensure related_bin_messages entries require both name and required fields."""
    valid_document = {
        "steps": {
            "01_demo.param": {
                "why": "demo",
                "why_now": "demo",
                "blog_text": "demo",
                "blog_url": "https://example.com",
                "wiki_text": "demo",
                "wiki_url": "https://example.com",
                "external_tool_text": "demo",
                "external_tool_url": "https://example.com",
                "mandatory_text": "100% mandatory (0% optional)",
                "related_bin_messages": {
                    "GPS": {
                        "name": "GPS",
                        "required": True,
                    }
                },
            }
        }
    }
    validate(instance=valid_document, schema=schema)

    invalid_document_missing_required = {
        "steps": {
            "01_demo.param": {
                "why": "demo",
                "why_now": "demo",
                "blog_text": "demo",
                "blog_url": "https://example.com",
                "wiki_text": "demo",
                "wiki_url": "https://example.com",
                "external_tool_text": "demo",
                "external_tool_url": "https://example.com",
                "mandatory_text": "100% mandatory (0% optional)",
                "related_bin_messages": {
                    "GPS": {
                        "name": "GPS",
                    }
                },
            }
        }
    }

    with pytest.raises(ValidationError, match=r"'required' is a required property"):
        validate(instance=invalid_document_missing_required, schema=schema)

    invalid_document_extra_property = {
        "steps": {
            "01_demo.param": {
                "why": "demo",
                "why_now": "demo",
                "blog_text": "demo",
                "blog_url": "https://example.com",
                "wiki_text": "demo",
                "wiki_url": "https://example.com",
                "external_tool_text": "demo",
                "external_tool_url": "https://example.com",
                "mandatory_text": "100% mandatory (0% optional)",
                "related_bin_messages": {
                    "GPS": {
                        "name": "GPS",
                        "required": True,
                        "unexpected": "boom",
                    }
                },
            }
        }
    }

    with pytest.raises(ValidationError, match=r"Additional properties are not allowed"):
        validate(instance=invalid_document_extra_property, schema=schema)


def test_arducopter_configuration_steps_bin_messages_each_have_a_required_message() -> None:
    """Ensure every step with related_bin_messages declares at least one required message."""
    arducopter_file = Path(__file__).parent.parent / "ardupilot_methodic_configurator" / "configuration_steps_ArduCopter.json"
    with open(arducopter_file, encoding="utf-8") as file:
        config = json.load(file)

    steps = config["steps"]
    steps_with_mappings = {step_name: step for step_name, step in steps.items() if step.get("related_bin_messages")}

    assert steps_with_mappings, "No configuration steps have related_bin_messages"

    for step_name, step in steps_with_mappings.items():
        messages = step["related_bin_messages"]
        has_required = any(msg_info.get("required", False) for msg_info in messages.values())
        assert has_required, f"Step '{step_name}' has no required message in related_bin_messages"


@pytest.mark.parametrize("vehicle_type", ["ArduCopter", "ArduPlane", "Heli", "Rover"])
def test_serial_rc_receiver_derives_rcin_protocol_for_each_vehicle_type(vehicle_type: str) -> None:
    """Selecting a serial RC Receiver connection assigns RCIN to every supported vehicle type."""
    configuration_steps_file = (
        Path(__file__).parent.parent / "ardupilot_methodic_configurator" / f"configuration_steps_{vehicle_type}.json"
    )
    with open(configuration_steps_file, encoding="utf-8") as file:
        config = json.load(file)

    step_file = next(name for name in config["steps"] if name.endswith("_remote_controller_receiver.param"))
    step_info = config["steps"][step_file]
    config_steps = ConfigurationSteps("vehicle_dir", vehicle_type)

    for serial_port in range(1, 10):
        serial_name = f"SERIAL{serial_port}"
        variables = {
            "vehicle_components": {"RC Receiver": {"FC Connection": {"Type": serial_name, "Protocol": "CRSF"}}},
            "doc_dict": {"RC_PROTOCOLS": {"values": {}, "Bitmask": {9: "CRSF"}}},
        }

        error = config_steps.compute_parameters(step_file, step_info, "derived", variables)

        assert error == ""
        assert config_steps.derived_parameters[step_file][f"{serial_name}_PROTOCOL"].value == 23.0

    non_serial_variables = {
        "vehicle_components": {"RC Receiver": {"FC Connection": {"Type": "RCin/SBUS", "Protocol": "CRSF"}}},
        "doc_dict": {"RC_PROTOCOLS": {"values": {}, "Bitmask": {9: "CRSF"}}},
    }
    error = config_steps.compute_parameters(step_file, step_info, "derived", non_serial_variables)

    assert error == ""
    assert not any(
        name.startswith("SERIAL") and name.endswith("_PROTOCOL") for name in config_steps.derived_parameters[step_file]
    )


def test_arduplane_configuration_steps_do_not_write_copter_only_parameters() -> None:
    """ArduPlane configuration steps must use QuadPlane Q_A_, Q_M_, and Q_P_ parameter groups."""
    configuration_steps_file = (
        Path(__file__).parent.parent / "ardupilot_methodic_configurator" / "configuration_steps_ArduPlane.json"
    )
    with open(configuration_steps_file, encoding="utf-8") as file:
        config = json.load(file)

    copter_only_parameter_names = {
        parameter_name
        for step in config["steps"].values()
        for section in ("add_parameters", "delete_parameters", "derived_parameters", "forced_parameters")
        for parameter_name in step.get(section, {})
        if parameter_name.startswith(("ATC_", "MOT_", "PSC_"))
    }

    assert not copter_only_parameter_names


def test_arduplane_configuration_steps_use_plane_parameter_names() -> None:
    """Plane configuration steps use the names exposed by ArduPlane firmware."""
    configuration_steps_file = (
        Path(__file__).parent.parent / "ardupilot_methodic_configurator" / "configuration_steps_ArduPlane.json"
    )
    with open(configuration_steps_file, encoding="utf-8") as file:
        config = json.load(file)

    steps = config["steps"]
    rc_step = steps["05_remote_controller_receiver.param"]
    attitude_step = steps["13_initial_atc.param"]
    throttle_step = steps["14_esc.param"]

    assert "THR_FS_VALUE" in rc_step["autoimport_nondefault_regexp"]
    assert "FS_THR_VALUE" not in rc_step["autoimport_nondefault_regexp"]
    assert all("FRAME_CLASS" not in step.get("derived_parameters", {}) for step in steps.values())
    assert "Q_FRAME_CLASS" in steps["08_esc_telemetry.param"]["derived_parameters"]
    expected_acceleration_parameters = {f"Q_A_{name}_{axis}_MAX" for name in ("ACCEL", "ACC") for axis in "PRY"}
    assert expected_acceleration_parameters <= set(attitude_step["derived_parameters"])
    assert "Q_A_ACC(EL)?_[PRY]_MAX$" in attitude_step["autoimport_nondefault_regexp"]
    assert "TKOFF_RPM_MIN" not in throttle_step["add_parameters"]
    assert "Q_TKOFF_RPM_MIN" in throttle_step["add_parameters"]


def test_arduplane_4_7_throttle_controller_uses_scaled_quadplane_acceleration_gains() -> None:
    """The renamed Plane 4.7 throttle gains retain the firmware conversion scale."""
    parameter_file = (
        Path(__file__).parent.parent
        / "ardupilot_methodic_configurator"
        / "vehicle_templates"
        / "ArduPlane"
        / "empty_4.7.x"
        / "28_throttle_controller.param"
    )
    values = {
        name: float(value)
        for line in parameter_file.read_text(encoding="utf-8").splitlines()
        if line.strip() and not line.lstrip().startswith("#")
        for name, value in [line.split(",", maxsplit=1)]
    }

    assert values["Q_P_D_ACC_I"] == pytest.approx(round(0.2 * PLANE_47_TEMPLATE_HOVER_THRUST, 6))
    assert values["Q_P_D_ACC_P"] == pytest.approx(round(0.1 * PLANE_47_TEMPLATE_HOVER_THRUST, 6))


def test_arduplane_4_7_throttle_controller_formulas_scale_hover_thrust() -> None:
    """The Plane 4.7 configuration formulas apply the documented 0.2/0.1 gains."""
    configuration_steps_file = (
        Path(__file__).parent.parent / "ardupilot_methodic_configurator" / "configuration_steps_ArduPlane.json"
    )
    config = json.loads(configuration_steps_file.read_text(encoding="utf-8"))
    config_steps = ConfigurationSteps("vehicle_dir", "ArduPlane")
    variables = {
        "fc_parameters": {"Q_M_THST_HOVER": PLANE_47_TEMPLATE_HOVER_THRUST},
        "vehicle_components": {"Flight Controller": {"Firmware": {"Version": "4.7.0"}}},
    }

    error = config_steps.compute_parameters(
        "28_throttle_controller.param",
        config["steps"]["28_throttle_controller.param"],
        "derived",
        variables,
    )

    assert error == ""
    derived = config_steps.derived_parameters["28_throttle_controller.param"]
    assert derived["Q_P_D_ACC_I"].value == pytest.approx(0.2 * PLANE_47_TEMPLATE_HOVER_THRUST)
    assert derived["Q_P_D_ACC_P"].value == pytest.approx(0.1 * PLANE_47_TEMPLATE_HOVER_THRUST)


def test_arduplane_4_7_throttle_controller_exports_six_decimal_gains(tmp_path: Path) -> None:
    """Computed Plane 4.7 gains retain their six-decimal parameter-file representation."""
    configuration_steps_file = (
        Path(__file__).parent.parent / "ardupilot_methodic_configurator" / "configuration_steps_ArduPlane.json"
    )
    config = json.loads(configuration_steps_file.read_text(encoding="utf-8"))
    config_steps = ConfigurationSteps("vehicle_dir", "ArduPlane")
    variables = {
        "fc_parameters": {"Q_M_THST_HOVER": PLANE_47_TEMPLATE_HOVER_THRUST},
        "vehicle_components": {"Flight Controller": {"Firmware": {"Version": "4.7.0"}}},
    }

    assert (
        config_steps.compute_parameters(
            "28_throttle_controller.param",
            config["steps"]["28_throttle_controller.param"],
            "derived",
            variables,
        )
        == ""
    )
    derived = config_steps.derived_parameters["28_throttle_controller.param"]
    output_file = tmp_path / "28_throttle_controller.param"
    ParDict({name: derived[name] for name in ("Q_P_D_ACC_I", "Q_P_D_ACC_P")}).export_to_param(str(output_file))

    parameter_lines = [line.split("  #", maxsplit=1)[0] for line in output_file.read_text(encoding="utf-8").splitlines()]
    assert parameter_lines == [
        "Q_P_D_ACC_I,0.040053",
        "Q_P_D_ACC_P,0.020026",
    ]


@pytest.mark.parametrize(
    "parameter_names",
    [
        {"Q_A_ACCEL_P_MAX", "Q_A_ACCEL_R_MAX", "Q_A_ACCEL_Y_MAX"},
        {"Q_A_ACC_P_MAX", "Q_A_ACC_R_MAX", "Q_A_ACC_Y_MAX"},
    ],
)
def test_arduplane_initial_attitude_formulas_evaluate_for_both_parameter_generations(
    parameter_names: set[str],
) -> None:
    """Both Plane acceleration parameter generations compute without expression errors."""
    configuration_steps_file = (
        Path(__file__).parent.parent / "ardupilot_methodic_configurator" / "configuration_steps_ArduPlane.json"
    )
    with open(configuration_steps_file, encoding="utf-8") as file:
        config = json.load(file)

    step_file = "13_initial_atc.param"
    config_steps = ConfigurationSteps("vehicle_dir", "ArduPlane")
    variables = {
        "fc_parameters": {"Q_ENABLE": 1.0, **dict.fromkeys(parameter_names, 0)},
        "vehicle_components": {"Propellers": {"Specifications": {"Diameter_inches": 3}}},
    }
    error = config_steps.compute_parameters(step_file, config["steps"][step_file], "derived", variables)

    assert error == ""
    assert parameter_names <= set(config_steps.derived_parameters[step_file])
    assert config_steps.derived_parameters[step_file]["Q_A_ANG_YAW_P"].value == pytest.approx(5.5)
    assert config_steps.derived_parameters[step_file]["Q_M_THST_EXPO"].value == pytest.approx(0.41)
    assert config_steps.derived_parameters[step_file]["INS_GYRO_FILTER"].value == pytest.approx(115)


@pytest.mark.parametrize(
    "fc_parameters",
    [
        {"Q_ENABLE": 0.0},
        {"Q_ENABLE": 0.0, "Q_FRAME_CLASS": 1.0, "Q_A_ACCEL_P_MAX": 10000.0},
        {"Q_FRAME_CLASS": 1.0, "Q_M_THST_EXPO": 0.58},
        {"Q_ENABLE": 2.0},
        {},
    ],
    ids=["conventional", "frame-class-alone", "missing-enable", "unsupported-enable", "unavailable"],
)
def test_plane_step_13_generates_only_common_accel_filter_without_quadplane_enable(fc_parameters: dict[str, float]) -> None:
    """Conventional and unknown Plane configurations do not generate QuadPlane or gyro-filter settings."""
    configuration_steps_file = (
        Path(__file__).parent.parent / "ardupilot_methodic_configurator" / "configuration_steps_ArduPlane.json"
    )
    step = json.loads(configuration_steps_file.read_text(encoding="utf-8"))["steps"]["13_initial_atc.param"]
    config_steps = ConfigurationSteps("vehicle_dir", "ArduPlane")
    variables = {
        "fc_parameters": fc_parameters,
        "vehicle_components": {"Propellers": {"Specifications": {"Diameter_inches": 10}}},
    }

    forced_error, derived_error = config_steps.compute_forced_and_derived_parameters("13_initial_atc.param", step, variables)

    assert forced_error == derived_error == ""
    assert set(config_steps.forced_parameters["13_initial_atc.param"]) == {"INS_ACCEL_FILTER"}
    assert not config_steps.derived_parameters.get("13_initial_atc.param")
    assert config_steps.forced_parameters["13_initial_atc.param"]["INS_ACCEL_FILTER"].value == 10


def test_plane_step_13_clears_stale_quadplane_rules_after_disable() -> None:
    """Re-evaluating the step after Q_ENABLE changes clears stale Q forced and derived values."""
    configuration_steps_file = (
        Path(__file__).parent.parent / "ardupilot_methodic_configurator" / "configuration_steps_ArduPlane.json"
    )
    step = json.loads(configuration_steps_file.read_text(encoding="utf-8"))["steps"]["13_initial_atc.param"]
    config_steps = ConfigurationSteps("vehicle_dir", "ArduPlane")
    variables = {
        "fc_parameters": {"Q_ENABLE": 1.0, "Q_A_ACCEL_P_MAX": 10000.0},
        "vehicle_components": {"Propellers": {"Specifications": {"Diameter_inches": 10}}},
    }

    assert config_steps.compute_forced_and_derived_parameters("13_initial_atc.param", step, variables) == ("", "")
    assert "Q_M_THST_HOVER" in config_steps.forced_parameters["13_initial_atc.param"]
    assert "Q_A_ACCEL_P_MAX" in config_steps.derived_parameters["13_initial_atc.param"]
    assert config_steps.derived_parameters["13_initial_atc.param"]["INS_GYRO_FILTER"].value == pytest.approx(42)
    assert config_steps.forced_parameters["13_initial_atc.param"]["Q_M_THST_HOVER"].value == pytest.approx(0.2)
    assert config_steps.forced_parameters["13_initial_atc.param"]["Q_A_THR_MIX_MAN"].value == pytest.approx(0.1)
    assert config_steps.forced_parameters["13_initial_atc.param"]["Q_A_RAT_YAW_FLTE"].value == pytest.approx(2)

    variables["fc_parameters"] = {"Q_ENABLE": 0.0, "Q_FRAME_CLASS": 1.0}
    assert config_steps.compute_forced_and_derived_parameters("13_initial_atc.param", step, variables) == ("", "")
    assert set(config_steps.forced_parameters["13_initial_atc.param"]) == {"INS_ACCEL_FILTER"}
    assert not config_steps.derived_parameters.get("13_initial_atc.param")


@pytest.mark.parametrize("template_name", ["normal_plane", "empty_4.7.x"])
def test_generic_plane_step_13_templates_only_preassign_accel_filter(template_name: str) -> None:
    """New generic Plane projects do not preassign a gyro filter or QuadPlane tuning defaults."""
    template_file = (
        Path(__file__).parent.parent
        / "ardupilot_methodic_configurator"
        / "vehicle_templates"
        / "ArduPlane"
        / template_name
        / "13_initial_atc.param"
    )
    names = {line.partition(",")[0] for line in template_file.read_text(encoding="utf-8").splitlines() if line}

    assert names == {"INS_ACCEL_FILTER"}


def test_copter_step_13_attitude_rules_remain_available_without_q_enable() -> None:
    """The Plane-specific gating does not change ArduCopter initial attitude tuning."""
    configuration_steps_file = (
        Path(__file__).parent.parent / "ardupilot_methodic_configurator" / "configuration_steps_ArduCopter.json"
    )
    step = json.loads(configuration_steps_file.read_text(encoding="utf-8"))["steps"]["13_initial_atc.param"]
    config_steps = ConfigurationSteps("vehicle_dir", "ArduCopter")
    variables = {
        "fc_parameters": {},
        "vehicle_components": {"Propellers": {"Specifications": {"Diameter_inches": 10}}},
    }

    assert config_steps.compute_forced_and_derived_parameters("13_initial_atc.param", step, variables) == ("", "")
    assert "ATC_RAT_PIT_FLTE" in config_steps.forced_parameters["13_initial_atc.param"]
    assert "ATC_ANG_YAW_P" in config_steps.derived_parameters["13_initial_atc.param"]


@pytest.mark.parametrize(
    ("firmware_version", "expected_parameter_names"),
    [
        ("4.6.3", {"Q_A_THR_MIX_MAN", "Q_M_THST_HOVER", "Q_P_ACCZ_I", "Q_P_ACCZ_P"}),
        ("4.7.0", {"Q_A_THR_MIX_MAN", "Q_M_THST_HOVER", "Q_P_D_ACC_I", "Q_P_D_ACC_P"}),
    ],
)
def test_arduplane_throttle_controller_uses_quadplane_parameters(
    firmware_version: str, expected_parameter_names: set[str]
) -> None:
    """Throttle-controller gains target the matching QuadPlane parameters for each firmware generation."""
    configuration_steps_file = (
        Path(__file__).parent.parent / "ardupilot_methodic_configurator" / "configuration_steps_ArduPlane.json"
    )
    with open(configuration_steps_file, encoding="utf-8") as file:
        config = json.load(file)

    config_steps = ConfigurationSteps("vehicle_dir", "ArduPlane")
    throttle_step_file = "28_throttle_controller.param"
    throttle_step = config["steps"][throttle_step_file]
    variables = {
        "fc_parameters": {"Q_M_THST_HOVER": 0.2},
        "vehicle_components": {"Flight Controller": {"Firmware": {"Version": firmware_version}}},
    }
    error = config_steps.compute_parameters(throttle_step_file, throttle_step, "derived", variables)

    assert error == ""
    assert set(config_steps.derived_parameters[throttle_step_file]) == expected_parameter_names
    assert config_steps.derived_parameters[throttle_step_file]["Q_M_THST_HOVER"].value == 0.2


@pytest.mark.parametrize(
    ("fc_parameters", "expected_loop_rate"),
    [
        ({"Q_ENABLE": 1, "SCHED_LOOP_RATE": 50}, 300),
        ({"Q_ENABLE": 0, "SCHED_LOOP_RATE": 50}, None),
        ({"SCHED_LOOP_RATE": 50}, None),
    ],
)
def test_arduplane_general_configuration_derives_quadplane_loop_rate(
    fc_parameters: dict[str, int], expected_loop_rate: int | None
) -> None:
    """
    A QuadPlane gets ArduPlane's 300 Hz QuadPlane loop rate in step 23, a fixed-wing Plane keeps the template's 50 Hz.

    ArduPlane raises the SCHED_LOOP_RATE default to 300 Hz when Q_ENABLE is set and refuses to arm a QuadPlane
    below 100 Hz, so the template's fixed-wing value must not reach a QuadPlane.
    """
    configuration_steps_file = (
        Path(__file__).parent.parent / "ardupilot_methodic_configurator" / "configuration_steps_ArduPlane.json"
    )
    with open(configuration_steps_file, encoding="utf-8") as file:
        config = json.load(file)

    step_file = "23_general_configuration.param"
    config_steps = ConfigurationSteps("vehicle_dir", "ArduPlane")
    variables = {
        "fc_parameters": fc_parameters,
        "vehicle_components": {"Flight Controller": {"Firmware": {"Version": "4.7.0"}}},
        "doc_dict": {},
    }
    error = config_steps.compute_parameters(step_file, config["steps"][step_file], "derived", variables)

    assert error == ""
    derived = config_steps.derived_parameters.get(step_file, ParDict())
    if expected_loop_rate is None:
        assert "SCHED_LOOP_RATE" not in derived
    else:
        assert derived["SCHED_LOOP_RATE"].value == expected_loop_rate


def test_arduplane_quadplane_only_steps_skip_missing_hover_thrust_without_warnings() -> None:
    """QuadPlane-only steps must not warn while evaluating a fixed-wing Plane without Q_M_THST_HOVER."""
    configuration_steps_file = (
        Path(__file__).parent.parent / "ardupilot_methodic_configurator" / "configuration_steps_ArduPlane.json"
    )
    with open(configuration_steps_file, encoding="utf-8") as file:
        config = json.load(file)

    fixed_wing_variables = {
        "fc_parameters": {},
        "vehicle_components": {"Flight Controller": {"Firmware": {"Version": "4.7.0"}}},
    }
    with patch("ardupilot_methodic_configurator.backend_filesystem_configuration_steps.logging_warning") as logging_warning:
        config_steps = ConfigurationSteps("vehicle_dir", "ArduPlane")
        error = config_steps.compute_parameters(
            "28_throttle_controller.param",
            config["steps"]["28_throttle_controller.param"],
            "derived",
            fixed_wing_variables,
        )
        motor_notch_error = config_steps.compute_parameters(
            "26_motor_notch_logging.param",
            config["steps"]["26_motor_notch_logging.param"],
            "forced",
            fixed_wing_variables,
        )

    assert error == ""
    assert motor_notch_error == ""
    logging_warning.assert_not_called()


@pytest.mark.parametrize(
    ("template_name", "expected_parameter_names"),
    [
        (
            "normal_plane",
            {"Q_A_THR_MIX_MAN", "Q_P_ACCZ_I", "Q_P_ACCZ_P"},
        ),
        (
            "empty_4.7.x",
            {"Q_A_THR_MIX_MAN", "Q_P_D_ACC_I", "Q_P_D_ACC_P"},
        ),
    ],
)
def test_arduplane_throttle_controller_templates_use_quadplane_parameters(
    template_name: str, expected_parameter_names: set[str]
) -> None:
    """Plane throttle-controller templates use the parameter spelling matching their firmware generation."""
    parameter_file = (
        Path(__file__).parent.parent
        / "ardupilot_methodic_configurator"
        / "vehicle_templates"
        / "ArduPlane"
        / template_name
        / "28_throttle_controller.param"
    )
    parameter_names = {line.partition(",")[0] for line in parameter_file.read_text(encoding="utf-8").splitlines() if line}

    assert parameter_names == expected_parameter_names


def find_json_files(directory) -> list[str]:
    """Find all configuration_steps_*.json files in the specified directory and its subdirectories."""
    json_files = []
    for root, _, files in os.walk(directory):
        for file in files:
            if (
                file.startswith("configuration_steps_")
                and file.endswith(".json")
                and file != "configuration_steps_schema.json"
            ):
                json_files.append(os.path.join(root, file))  # noqa: PERF401
    return json_files


def git_tracked_json_files() -> list[str]:
    """Find all git tracked configuration_steps_*.json files in the repository."""
    try:
        files = subprocess.check_output(["git", "ls-files"], encoding="utf-8").splitlines()  # noqa: S607
        return [
            f
            for f in files
            if fnmatch.fnmatch(os.path.basename(f), "configuration_steps_*.json")
            and os.path.basename(f) != "configuration_steps_schema.json"
        ]
    except (subprocess.CalledProcessError, FileNotFoundError):
        return find_json_files(".")


@pytest.mark.parametrize("json_file", git_tracked_json_files())
def test_json_schema(json_file) -> None:
    """Test that the JSON files conform to the predefined schema."""
    with open(json_file, encoding="utf-8") as file:
        json_data = json.load(file)

    # Validate the JSON data against the schema
    try:
        validate(instance=json_data, schema=schema)
    except ValidationError as e:
        error_type = e.validator  # This gives the type of validation (for example, 'required', 'type', etc.)
        error_path = e.path  # This gives the path in the JSON that caused the error
        pytest.fail(f"Validation error in {json_file} - Error Type: {error_type}, Path: {error_path}")
        # pytest.fail(f"Validation error in {json_file}: {e.message}")


@pytest.mark.parametrize("json_file", git_tracked_json_files())
def test_file_transfers_use_lists(json_file) -> None:
    """Bundled configuration steps consistently use the multi-file format."""
    with open(json_file, encoding="utf-8") as file:
        steps = json.load(file)["steps"]

    for step_name, step in steps.items():
        for field in ("download_file", "upload_file"):
            if field in step:
                assert isinstance(step[field], list), f"{json_file}: {step_name}.{field}"
                assert step[field], f"{json_file}: {step_name}.{field} is empty"


@pytest.mark.parametrize(
    ("field", "entry"),
    [
        ("download_file", {"source_url": "https://example.com/file.lua", "dest_local": "file.lua"}),
        ("upload_file", {"source_local": "file.lua", "dest_on_fc": "/APM/Scripts/file.lua"}),
    ],
)
@pytest.mark.parametrize("use_array", [True, False])
def test_user_can_validate_legacy_and_array_file_transfers(field: str, entry: dict[str, str], use_array: bool) -> None:
    """Both single-file formats are accepted by standalone schema validation."""
    step = {
        "why": "demo",
        "why_now": "demo",
        "blog_text": "demo",
        "blog_url": "https://example.com",
        "wiki_text": "demo",
        "wiki_url": "https://example.com",
        "external_tool_text": "demo",
        "external_tool_url": "https://example.com",
        "mandatory_text": "100% mandatory (0% optional)",
        field: [entry] if use_array else entry,
    }
    document = {"steps": {"01_demo.param": step}}

    validate(instance=document, schema=schema)


@pytest.mark.parametrize("field", ["download_file", "upload_file"])
@pytest.mark.parametrize("invalid_transfer", [None, "file.lua", 42, [], {}, [{}], [[{}]]])
def test_schema_rejects_invalid_file_transfers_in_both_formats(field: str, invalid_transfer: object) -> None:
    """Supporting legacy objects must not accept missing properties or malformed transfer values."""
    transfer_schema = {
        "$defs": schema["$defs"],
        **schema["properties"]["steps"]["patternProperties"]["^[0-9]+_.+\\.param$"]["properties"][field],
    }
    with pytest.raises(ValidationError):
        validate(instance=invalid_transfer, schema=transfer_schema)


@pytest.mark.parametrize("vehicle_type", ["ArduCopter", "ArduPlane", "Heli", "Rover"])
def test_waypoint_advance_script_is_transferred_during_magfit_setup(vehicle_type) -> None:
    """Install advance-wp alongside the MAGFit helper, not in the quick-tune step."""
    path = os.path.join("ardupilot_methodic_configurator", f"configuration_steps_{vehicle_type}.json")
    with open(path, encoding="utf-8") as file:
        steps = json.load(file)["steps"]

    quick_tune_step = next(step for filename, step in steps.items() if filename.endswith("_quick_tune_setup.param"))
    if vehicle_type == "ArduPlane":
        # Plane has Quicktune built into the firmware (QWIK_* parameters), so no script is transferred.
        assert "download_file" not in quick_tune_step
        assert "upload_file" not in quick_tune_step
    else:
        assert quick_tune_step["download_file"][0]["source_url"] == (
            "https://raw.githubusercontent.com/ArduPilot/ardupilot/Copter-4.5/"
            "libraries/AP_Scripting/applets/VTOL-quicktune.lua"
        )
        assert {entry["dest_local"] for entry in quick_tune_step["download_file"]} == {"VTOL-quicktune.lua"}
        assert {entry["dest_on_fc"] for entry in quick_tune_step["upload_file"]} == {"/APM/Scripts/VTOL-quicktune.lua"}

    magfit_step = next(step for filename, step in steps.items() if filename.endswith("_inflight_magnetometer_fit_setup.param"))
    assert {entry["dest_local"] for entry in magfit_step["download_file"]} == {
        "copter-magfit-helper.lua",
        "advance-wp.lua",
    }
    assert {entry["dest_on_fc"] for entry in magfit_step["upload_file"]} == {
        "/APM/Scripts/copter-magfit-helper.lua",
        "/APM/Scripts/advance-wp.lua",
    }
    assert {entry["source_local"] for entry in magfit_step["upload_file"]} == {
        entry["dest_local"] for entry in magfit_step["download_file"]
    }


@pytest.mark.parametrize("json_file", git_tracked_json_files())
def test_user_can_follow_every_optional_step_jump(json_file: str) -> None:
    """
    Optional workflow jumps always lead to an available configuration step.

    GIVEN: Any packaged or template-specific configuration sequence
    WHEN: The user skips an optional workflow
    THEN: Every offered destination exists in that same sequence
    """
    steps = json.loads(Path(json_file).read_text(encoding="utf-8"))["steps"]
    for filename, step in steps.items():
        for destination in step.get("jump_possible", {}):
            assert destination in steps, f"{json_file}: {filename} jumps to missing {destination}"


@pytest.mark.parametrize("vehicle_type", ["Heli", "Rover"])
def test_user_can_calibrate_sensors_and_configure_outputs_in_separate_steps(vehicle_type: str) -> None:
    """
    Sensor calibration, output assignments and mode selection have their own workflow steps.

    GIVEN: A packaged Heli or Rover configuration
    WHEN: The user follows its numbered steps
    THEN: Accelerometer, level and compass calibration have the appropriate controls,
          and outputs and operating modes can be reviewed separately
    """
    configuration = Path("ardupilot_methodic_configurator") / f"configuration_steps_{vehicle_type}.json"
    steps = json.loads(configuration.read_text(encoding="utf-8"))["steps"]
    for suffix, plugin in (
        ("_accelerometer_calibration.param", "accelerometer_calibration"),
        ("_accelerometer_level.param", "level_calibration"),
        ("_compass_calibration.param", "compass_calibration"),
    ):
        matching_steps = [step for name, step in steps.items() if name.endswith(suffix)]
        assert len(matching_steps) == 1
        assert matching_steps[0]["plugin"]["name"] == plugin
    assert not any("_mp_setup_mandatory_hardware" in name for name in steps)
    outputs = next(step for name, step in steps.items() if name.endswith("_servo_outputs.param"))
    assert "SERVO1_FUNCTION" in outputs["add_parameters"]
    assert "plugin" not in outputs  # Multicopter motor recommendations do not apply to these vehicles.
    modes = next(step for name, step in steps.items() if name.endswith("_flight_modes.param"))
    mode_pattern = "MODE[1-6]" if vehicle_type == "Rover" else "FLTMODE[1-6]"
    assert mode_pattern in modes["autoimport_nondefault_regexp"]


@pytest.mark.parametrize("vehicle_type", ["ArduCopter", "ArduPlane"])
def test_user_can_calibrate_rc_controller_on_copter_plane_and_quadplane(vehicle_type: str) -> None:
    """
    The RC controller step offers the RC calibration plugin with its RCMAP parameters.

    GIVEN: A packaged ArduCopter or ArduPlane (including QuadPlane) configuration
    WHEN: The user reaches the RC controller step
    THEN: The RC calibration plugin is shown and the RCMAP channel mappings are available to edit
    """
    configuration = Path("ardupilot_methodic_configurator") / f"configuration_steps_{vehicle_type}.json"
    steps = json.loads(configuration.read_text(encoding="utf-8"))["steps"]
    rc_controller = steps["06_remote_controller_controller.param"]
    assert rc_controller["plugin"] == {"name": "rc_calibration", "placement": "left"}
    for axis in ("ROLL", "PITCH", "THROTTLE", "YAW"):
        assert f"RCMAP_{axis}" in rc_controller["add_parameters"]
