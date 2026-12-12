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
from ardupilot_methodic_configurator.data_model_configuration_step import get_auto_importable_parameter_names
from ardupilot_methodic_configurator.data_model_par_dict import Par, ParDict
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


@pytest.mark.parametrize(
    ("vehicle", "voltage_parameter"),
    [("ArduCopter", "MOT_BAT_VOLT_MIN"), ("ArduPlane", "Q_M_BAT_VOLT_MIN"), ("Heli", "H_DDFP_BAT_V_MIN"), ("Rover", None)],
)
def test_battery_steps_separate_monitor_hardware_from_battery_settings(vehicle: str, voltage_parameter: str | None) -> None:
    """
    The battery monitor setup owns the connected monitor's hardware settings.

    GIVEN: A vehicle with nondefault settings for several battery monitors
    WHEN: The battery monitor and battery steps import flight controller parameters
    THEN: The monitor step receives hardware settings and sum masks; the battery step receives thresholds and compensation.
    """
    configuration = ConfigurationSteps("", vehicle)
    configuration.re_init("", vehicle)
    monitor = next(step for name, step in configuration.configuration_steps.items() if name.endswith("_battery_monitor.param"))
    battery_file = next(name for name in configuration.configuration_steps if name.endswith("_battery.param"))
    battery = configuration.configuration_steps[battery_file]
    monitor_values = {
        "BATT_VOLT_PIN": 13,
        "BATT2_I2C_BUS": 1,
        "BATT3_MONITOR": 8,
        "BATT3_SUM_MASK": 3,
        "BATT3_VOLT_MULT": 18.45,
        "BATT9_CURR_PIN": 12,
    }
    battery_values = {"BATT_ARM_VOLT": 14.4, "BATT2_CAPACITY": 3000, "BATT3_FS_LOW_ACT": 2}
    if voltage_parameter is not None:
        battery_values[voltage_parameter] = 12.0
    live = monitor_values | battery_values
    defaults = {name: Par(0) for name in live}

    assert get_auto_importable_parameter_names(monitor, live, defaults) == set(monitor_values)
    assert get_auto_importable_parameter_names(battery, live, defaults) == set(battery_values)
    removed_from_battery = configuration.compute_deletions(battery_file, battery, {"fc_parameters": live})
    assert {"BATT_VOLT_PIN", "BATT2_I2C_BUS"} <= removed_from_battery
    assert not removed_from_battery.intersection(battery_values)


@pytest.mark.parametrize("vehicle", ["ArduCopter", "ArduPlane", "Heli", "Rover"])
def test_monitor_settings_are_imported_only_by_monitor_step_and_removed_from_battery_step(vehicle: str) -> None:
    """
    Previously saved monitor settings are cleaned up even with no controller connected.

    GIVEN: Monitor type, options, and sum masks for any supported battery instance
    WHEN: The application imports live parameters or cleans up an existing battery step
    THEN: Only the monitor step imports those parameters and the battery step removes any saved copies.
    """
    configuration = ConfigurationSteps("", vehicle)
    configuration.re_init("", vehicle)
    steps = configuration.configuration_steps
    monitor_file = next(name for name in steps if name.endswith("_battery_monitor.param"))
    battery_file = next(name for name in steps if name.endswith("_battery.param"))
    prefixes = ("BATT", *(f"BATT{index}" for index in range(2, 10)))
    monitor_values = {f"{prefix}_{suffix}": 1 for prefix in prefixes for suffix in ("MONITOR", "OPTIONS", "SUM_MASK")}
    defaults = {name: Par(0) for name in monitor_values}

    for filename, step in steps.items():
        imported = get_auto_importable_parameter_names(step, monitor_values, defaults)
        assert imported == (set(monitor_values) if filename == monitor_file else set()), filename

    removed = configuration.compute_deletions(battery_file, steps[battery_file], {"fc_parameters": {}})
    assert monitor_values.keys() <= removed
    assert not {"BATT_FS_LOW_ACT", "BATT2_CAPACITY", "BATT9_LOW_VOLT"} & removed


@pytest.mark.parametrize("vehicle", ["ArduPlane", "Heli", "Rover"])
@pytest.mark.parametrize(
    ("connection", "protocol", "expected"),
    [
        ("Analog", "Analog Voltage and Current", {"BATT_AMP_PERVLT", "BATT_CURR_PIN", "BATT_VOLT_MULT", "BATT_VOLT_PIN"}),
        ("Analog", "Analog Voltage Only", {"BATT_VOLT_MULT", "BATT_VOLT_PIN"}),
        ("I2C1", "SMBus-Generic", set()),
    ],
)
def test_battery_monitor_step_copies_calibration_for_the_selected_connection(
    vehicle: str, connection: str, protocol: str, expected: set[str]
) -> None:
    """
    Required analog calibration values are brought into the monitor step even at firmware defaults.

    GIVEN: The flight controller reports calibration and pin values
    WHEN: The user selects an analog or digital monitor connection
    THEN: Only the relevant analog calibration and pin values are brought into the monitor step.
    """
    configuration = ConfigurationSteps("", vehicle)
    configuration.re_init("", vehicle)
    name = next(name for name in configuration.configuration_steps if name.endswith("_battery_monitor.param"))
    step = configuration.configuration_steps[name]
    live = {"BATT_AMP_PERVLT": 36.36, "BATT_CURR_PIN": 12, "BATT_VOLT_MULT": 18.45, "BATT_VOLT_PIN": 13}
    variables = {
        "vehicle_components": {"Battery Monitor": {"FC Connection": {"Type": connection, "Protocol": protocol}}},
        "fc_parameters": live,
    }

    deletions = configuration.compute_deletions(name, step, variables)
    configuration.compute_add_parameters(name, step, variables, parameters_to_delete=deletions)

    assert {key: value.value for key, value in configuration.add_parameters.get(name, {}).items()} == {
        key: live[key] for key in expected
    }


@pytest.mark.parametrize(
    ("vehicle_type", "step_file"),
    [
        ("ArduCopter", "14_esc.param"),
        ("ArduPlane", "14_esc.param"),
        ("Heli", "17_esc.param"),
        ("Rover", "24_esc.param"),
    ],
)
@pytest.mark.parametrize(
    ("protocol", "overrides", "expected"),
    [
        (
            "DShot300",
            {},
            {
                "SERVO_BLH_MASK": 0,
                "SERVO_BLH_OTYPE": 0,
                "SERVO_BLH_RVMASK": 2,
                "SERVO_BLH_3DMASK": 4,
                "SERVO_BLH_BDMASK": 6,
                "SERVO_DSHOT_RATE": 3,
                "SERVO_DSHOT_ESC": 1,
            },
        ),
        ("FETtecOneWire", {}, {"SERVO_FTW_MASK": 0, "SERVO_FTW_RVMASK": 8}),
        (
            "Normal",
            {"SERVO_BLH_MASK": 6, "SERVO_BLH_OTYPE": 5},
            {
                "SERVO_BLH_MASK": 6,
                "SERVO_BLH_OTYPE": 5,
                "SERVO_BLH_RVMASK": 2,
                "SERVO_BLH_3DMASK": 4,
                "SERVO_BLH_BDMASK": 6,
                "SERVO_DSHOT_RATE": 3,
                "SERVO_DSHOT_ESC": 1,
            },
        ),
        (
            "Normal",
            {"SERVO_BLH_MASK": 6, "SERVO_BLH_OTYPE": 1},
            {"SERVO_BLH_MASK": 6, "SERVO_BLH_OTYPE": 1},
        ),
        ("Normal", {"SERVO_FTW_MASK": 15}, {"SERVO_FTW_MASK": 15, "SERVO_FTW_RVMASK": 8}),
        ("Normal", {}, {}),
        ("DroneCAN", {}, {}),
    ],
)
def test_esc_step_imports_controller_settings_for_active_protocols(
    vehicle_type: str, step_file: str, protocol: str, overrides: dict[str, int], expected: dict[str, int]
) -> None:
    """
    Preserve applicable ESC settings when importing a controller's parameters.

    GIVEN: A controller reporting global output settings and a selected ESC protocol
    WHEN: The built-in ESC step copies settings from the controller
    THEN: It preserves settings for the selected protocol and any explicitly enabled ESC outputs.
    """
    path = Path(__file__).parent.parent / "ardupilot_methodic_configurator" / f"configuration_steps_{vehicle_type}.json"
    steps = json.loads(path.read_text(encoding="utf-8"))["steps"]
    config_steps = ConfigurationSteps("vehicle_dir", vehicle_type)
    fc_parameters = {
        "SERVO_BLH_MASK": 0,
        "SERVO_BLH_OTYPE": 0,
        "SERVO_BLH_RVMASK": 2,
        "SERVO_BLH_3DMASK": 4,
        "SERVO_BLH_BDMASK": 6,
        "SERVO_DSHOT_RATE": 3,
        "SERVO_DSHOT_ESC": 1,
        "SERVO_FTW_MASK": 0,
        "SERVO_FTW_RVMASK": 8,
        "SERVO_RATE": 100,
    } | overrides
    variables = {
        "fc_parameters": fc_parameters,
        "vehicle_components": {"ESC": {"FC->ESC Connection": {"Protocol": protocol}, "ESC->FC Telemetry": {"Type": "None"}}},
    }

    config_steps.compute_add_parameters(step_file, steps[step_file], variables)

    imported = config_steps.add_parameters.get(step_file, ParDict())
    assert {name: parameter.value for name, parameter in imported.items()} == expected


@pytest.mark.parametrize(
    ("frame_component", "controller_frame", "tail_is_servo"),
    [
        (None, 7, True),
        ("Undefined", 7, True),
        ("Tri", None, True),
        ("Tri", 1, True),
        ("Octa", 7, False),
    ],
)
def test_arduplane_esc_step_keeps_endpoints_for_assigned_propulsion_outputs(
    caplog: pytest.LogCaptureFixture, frame_component: str | None, controller_frame: int | None, *, tail_is_servo: bool
) -> None:
    """
    Review PWM endpoints for propulsion outputs in the ESC step.

    GIVEN: A QuadPlane with propulsion outputs, a control surface, and a Motor 7 assignment
    WHEN: The ESC step evaluates the assignments and the component and controller frame classes differ
    THEN: Only known nonpropulsion endpoints are removed, treating Motor 7 as a servo when the selected frame is Tri
    """
    # Given
    filename = "14_esc.param"
    configuration = ConfigurationSteps("", "ArduPlane")
    existing = ParDict({"SERVO1_MIN": Par(1050), "SERVO2_MAX": Par(1950), "SERVO3_MIN": Par(1100), "SERVO16_MAX": Par(1950)})
    variables = {
        "fc_parameters": {
            **({"Q_FRAME_CLASS": controller_frame} if controller_frame is not None else {}),
            "SERVO1_FUNCTION": 70,
            "SERVO1_MIN": 1000,
            "SERVO1_MAX": 2000,
            "SERVO2_FUNCTION": 4,
            "SERVO2_MAX": 2000,
            "SERVO16_FUNCTION": 39,
            "SERVO16_MIN": 1000,
            "SERVO32_FUNCTION": 33,
            "SERVO32_MIN": 1100,
            "SERVO32_MAX": 1900,
        },
        "vehicle_components": {
            "ESC": {"FC->ESC Connection": {"Protocol": "Normal"}, "ESC->FC Telemetry": {"Type": "None"}},
            **({"Frame": {"Specifications": {"Frame class": frame_component}}} if frame_component is not None else {}),
        },
    }

    # When
    configuration.re_init("", "ArduPlane")
    step = configuration.configuration_steps[filename]
    deletions = configuration.compute_deletions(filename, step, variables)
    configuration.compute_add_parameters(filename, step, variables, existing, deletions)

    # Then
    additions = configuration.add_parameters[filename]
    assert {name: row.value for name, row in additions.items() if name.endswith(("_MIN", "_MAX"))} == {
        "SERVO1_MAX": 2000,
        "SERVO32_MIN": 1100,
        "SERVO32_MAX": 1900,
        **({} if tail_is_servo else {"SERVO16_MIN": 1000}),
    }
    assert deletions.intersection(existing) == ({"SERVO2_MAX", "SERVO16_MAX"} if tail_is_servo else {"SERVO2_MAX"})
    assert ("SERVO16_FUNCTION" in additions) is not tail_is_servo
    assert "without complementary 'if' guards" not in caplog.text


@pytest.mark.parametrize("vehicle", ["ArduCopter", "ArduPlane", "Heli", "Rover"])
def test_controller_servo_globals_are_autoimported_by_their_steps(vehicle: str) -> None:
    """
    Keep global servo output settings when the ESC and servo output steps import live parameters.

    GIVEN: A controller with non-default global servo output settings, including the enable flag for outputs 17-32
    WHEN: The ESC and servo output steps determine which parameters to auto-import
    THEN: The servo output step imports all of the global settings, including the enable flag for outputs 17-32
    """
    configuration = ConfigurationSteps("", vehicle)
    configuration.re_init("", vehicle)
    steps = configuration.configuration_steps
    esc_file = next(name for name in steps if name.endswith("_esc.param"))
    servo_file = next(name for name in steps if name.endswith("_servo_outputs.param"))
    live = {
        "SERVO_32_ENABLE": 1,
        "SERVO_AUTO_TRIM": 1,
        "SERVO_BLH_PORT": 2,
        "SERVO_GPIO_MASK": 3,
        "SERVO_RC_FS_MSK": 2,
        "SERVO_SBUS_RATE": 100,
        "SERVO_VOLZ_BAUD": 5,
    }
    defaults = {name: Par(0) for name in live}

    assert get_auto_importable_parameter_names(steps[esc_file], live, defaults) == set()
    assert get_auto_importable_parameter_names(steps[servo_file], live, defaults) == set(live)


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


def test_arduplane_4_7_throttle_template_leaves_gains_unassigned() -> None:
    """The generic template leaves learned QuadPlane gains for review with FC evidence."""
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

    assert values == {}


def test_arduplane_4_7_throttle_controller_formulas_scale_hover_thrust() -> None:
    """The Plane 4.7 configuration formulas apply the documented 0.2/0.1 gains."""
    configuration_steps_file = (
        Path(__file__).parent.parent / "ardupilot_methodic_configurator" / "configuration_steps_ArduPlane.json"
    )
    config = json.loads(configuration_steps_file.read_text(encoding="utf-8"))
    config_steps = ConfigurationSteps("vehicle_dir", "ArduPlane")
    variables = {
        "fc_parameters": {"Q_ENABLE": 2, "Q_M_THST_HOVER": PLANE_47_TEMPLATE_HOVER_THRUST},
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
        "fc_parameters": {"Q_ENABLE": 2, "Q_M_THST_HOVER": PLANE_47_TEMPLATE_HOVER_THRUST},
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
@pytest.mark.parametrize("q_enable", [1, 2])
def test_arduplane_initial_attitude_formulas_evaluate_for_both_parameter_generations(
    parameter_names: set[str],
    q_enable: int,
) -> None:
    """Both Plane acceleration parameter generations compute without expression errors."""
    configuration_steps_file = (
        Path(__file__).parent.parent / "ardupilot_methodic_configurator" / "configuration_steps_ArduPlane.json"
    )
    with open(configuration_steps_file, encoding="utf-8") as file:
        config = json.load(file)

    step_file = "13_initial_atc.param"
    config_steps = ConfigurationSteps("vehicle_dir", "ArduPlane")
    error = config_steps.compute_parameters(
        step_file,
        config["steps"][step_file],
        "derived",
        {
            "fc_parameters": {"Q_ENABLE": q_enable, **dict.fromkeys(parameter_names, 0)},
            "vehicle_components": {"Propellers": {"Specifications": {"Diameter_inches": 3}}},
        },
    )

    assert error == ""
    assert parameter_names | {"INS_GYRO_FILTER"} <= set(config_steps.derived_parameters[step_file])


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
        "fc_parameters": {"Q_ENABLE": 1, "Q_M_THST_HOVER": 0.2},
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


@pytest.mark.parametrize("template_name", ["normal_plane", "empty_4.7.x"])
def test_arduplane_throttle_templates_leave_hover_settings_unassigned(template_name: str) -> None:
    """GIVEN generic Plane templates, WHEN reading Step 28, THEN no hover settings are preassigned."""
    parameter_file = (
        Path(__file__).parent.parent
        / "ardupilot_methodic_configurator"
        / "vehicle_templates"
        / "ArduPlane"
        / template_name
        / "28_throttle_controller.param"
    )
    parameter_names = {line.partition(",")[0] for line in parameter_file.read_text(encoding="utf-8").splitlines() if line}

    assert parameter_names == set()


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
        jump = step.get("jump_possible", {})
        branches = (jump["then"], jump["else"]) if "if" in jump else (jump,)
        for branch in branches:
            for destination, option in branch.items():
                assert destination in steps, f"{json_file}: {filename} jumps to missing {destination}"
                if isinstance(option, dict):
                    assert option["continue_to"] in steps, f"{json_file}: {filename} has a missing continuation"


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


@pytest.mark.parametrize(
    "fc_parameters",
    [
        {"Q_ENABLE": 0},
        {
            "Q_ENABLE": 0,
            "Q_FRAME_CLASS": 1,
            "Q_A_ACCEL_P_MAX": 10000,
            "Q_A_ACCEL_R_MAX": 10000,
            "Q_A_ACCEL_Y_MAX": 8000,
            "Q_A_ACC_P_MAX": 100,
            "Q_A_ACC_R_MAX": 100,
            "Q_A_ACC_Y_MAX": 80,
        },
        {"Q_FRAME_CLASS": 1},
        {},
        None,
    ],
)
def test_plane_initial_attitude_requires_nonzero_quadplane_enable(fc_parameters: dict[str, float] | None) -> None:
    """GIVEN disabled or unknown QuadPlane status, WHEN Step 13 evaluates, THEN only the common filter is forced."""
    path = Path(__file__).parent.parent / "ardupilot_methodic_configurator" / "configuration_steps_ArduPlane.json"
    step = json.loads(path.read_text(encoding="utf-8"))["steps"]["13_initial_atc.param"]
    rules = ConfigurationSteps("vehicle_dir", "ArduPlane")
    variables: dict[str, object] = {"vehicle_components": {"Propellers": {"Specifications": {"Diameter_inches": 10}}}}
    if fc_parameters is not None:
        variables["fc_parameters"] = fc_parameters
    assert rules.compute_forced_and_derived_parameters("13_initial_atc.param", step, variables) == ("", "")
    assert {name: par.value for name, par in rules.forced_parameters["13_initial_atc.param"].items()} == {
        "INS_ACCEL_FILTER": 10
    }
    assert not rules.derived_parameters.get("13_initial_atc.param")


@pytest.mark.parametrize("snapshot", [{"Q_ENABLE": 0, "Q_M_THST_HOVER": 0.2}, {"Q_FRAME_CLASS": 1}, {}, {"Q_ENABLE": 2}])
def test_plane_hover_rules_require_enablement_and_hover_evidence(snapshot: dict[str, float]) -> None:
    """GIVEN incomplete or disabled hover context, WHEN Step 28 evaluates, THEN no measured gains are invented."""
    path = Path(__file__).parent.parent / "ardupilot_methodic_configurator" / "configuration_steps_ArduPlane.json"
    step = json.loads(path.read_text(encoding="utf-8"))["steps"]["28_throttle_controller.param"]
    rules = ConfigurationSteps("", "ArduPlane")
    assert rules.compute_parameters("step", step, "derived", {"fc_parameters": snapshot}) == ""
    expected = {"Q_A_THR_MIX_MAN"} if snapshot.get("Q_ENABLE", 0) else set()
    assert set(rules.derived_parameters.get("step", {})) == expected
