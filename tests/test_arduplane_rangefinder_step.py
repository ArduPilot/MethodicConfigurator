#!/usr/bin/env python3
"""
Check that ArduPlane step 62 follows the Rangefinder connection chosen in the component editor.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2026 ArduPilot Methodic Configurator contributors

SPDX-License-Identifier: GPL-3.0-or-later
"""

from pathlib import Path
from unittest.mock import MagicMock

import pytest

from ardupilot_methodic_configurator.backend_filesystem import LocalFilesystem
from ardupilot_methodic_configurator.backend_filesystem_configuration_steps import ConfigurationSteps
from ardupilot_methodic_configurator.data_model_par_dict import ParDict
from ardupilot_methodic_configurator.data_model_parameter_editor import ParameterEditor

TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "ardupilot_methodic_configurator" / "vehicle_templates" / "ArduPlane"
STEP = "62_range_finder.param"
TEMPLATES = ("empty_4.7.x", "normal_plane")
SERIAL_NAMES = tuple(f"SERIAL{port}_{suffix}" for port in range(1, 9) for suffix in ("PROTOCOL", "BAUD"))
# A small stand-in for the downloaded parameter metadata: only what the step needs
DOC = {
    "RNGFND1_TYPE": {
        "values": {
            "0": "None",
            "5": "PWM",
            "7": "LightWareI2C",
            "8": "LightWareSerial",
            "22": "PWM",
            "24": "DroneCAN",
        },
        "Bitmask": {},
    }
}


def step_parameters(template: str, rangefinder: tuple[str, str] | None) -> dict[str, float]:
    """
    Open step 62 of a Plane template in the parameter editor and return the values it would offer.

    rangefinder is (connection type, protocol), or None for a project without a Rangefinder component.
    """
    template_dir = str(TEMPLATES_DIR / template)
    # pylint: disable=duplicate-code
    filesystem = LocalFilesystem(
        template_dir,
        "ArduPlane",
        "4.7.0",
        allow_editing_template_files=False,
        save_component_to_system_templates=False,
        load_project=False,
    )
    # pylint: enable=duplicate-code
    ConfigurationSteps.re_init(filesystem, template_dir, "ArduPlane")
    filesystem.file_parameters = filesystem.read_params_from_files()
    filesystem.doc_dict = DOC
    filesystem.param_default_dict = ParDict()
    assert filesystem.load_vehicle_components_json_data(template_dir)
    data = filesystem.vehicle_components_fs.data
    assert data is not None
    components = data["Components"]
    components.pop("Rangefinder", None)
    if rangefinder is not None:
        connection, protocol = rangefinder
        components["Rangefinder"] = {
            "Product": {"Manufacturer": "", "Model": ""},
            "FC Connection": {"Type": connection, "Protocol": protocol},
        }

    flight_controller = MagicMock()
    flight_controller.fc_parameters = {}
    editor = ParameterEditor(STEP, flight_controller, filesystem)
    errors, _infos = editor._repopulate_configuration_step_parameters()  # pylint: disable=protected-access

    assert not errors
    return {name: parameter.get_new_value() for name, parameter in editor.current_step_parameters.items()}


def serial_values(values: dict[str, float]) -> dict[str, float]:
    return {name: value for name, value in values.items() if name in SERIAL_NAMES}


@pytest.mark.parametrize("template", TEMPLATES)
def test_project_without_a_rangefinder_component_keeps_the_file_values(template: str) -> None:
    """
    Existing projects are not changed.

    GIVEN: A Plane project whose components have no Rangefinder
    WHEN: The user opens the rangefinder step
    THEN: The step offers exactly the values stored in its file, without errors
    """
    file_values = {}
    for line in (TEMPLATES_DIR / template / STEP).read_text(encoding="utf-8").splitlines():
        name, value = line.split(",", maxsplit=1)
        file_values[name] = float(value.partition("#")[0])

    assert step_parameters(template, None) == file_values


@pytest.mark.parametrize("template", TEMPLATES)
def test_unconfigured_rangefinder_changes_nothing(template: str) -> None:
    """
    A Rangefinder set to None does not switch a sensor off.

    GIVEN: A Plane project whose Rangefinder component is set to None
    WHEN: The user opens the rangefinder step
    THEN: The step offers the same values as without the component
    """
    assert step_parameters(template, ("None", "None")) == step_parameters(template, None)


@pytest.mark.parametrize("template", TEMPLATES)
@pytest.mark.parametrize("port", ["SERIAL1", "SERIAL4"])
def test_serial_rangefinder_sets_type_and_protocol_on_the_chosen_port(template: str, port: str) -> None:
    """
    A serial rangefinder configures the port the user picked.

    GIVEN: A serial rangefinder connected to a serial port
    WHEN: The user opens the rangefinder step
    THEN: RNGFND1_TYPE matches the sensor and only the chosen port is set to the Rangefinder protocol
    """
    values = step_parameters(template, (port, "LightWareSerial"))

    assert values["RNGFND1_TYPE"] == 8
    assert values[f"{port}_PROTOCOL"] == 9
    assert {name for name in serial_values(values) if not name.startswith(f"{port}_")} == set()


def test_moving_the_example_rangefinder_moves_its_baud_rate() -> None:
    """
    The baud rate follows the rangefinder to another port.

    GIVEN: The normal_plane example, whose rangefinder file settings are on SERIAL1
    WHEN: The user moves the rangefinder to SERIAL4 and opens the step
    THEN: The stored baud rate moves to SERIAL4 and nothing is left on SERIAL1
    """
    values = step_parameters("normal_plane", ("SERIAL4", "LightWareSerial"))

    assert serial_values(values) == {"SERIAL4_BAUD": 9, "SERIAL4_PROTOCOL": 9}


@pytest.mark.parametrize(
    ("connection", "protocol", "type_number"),
    [("I2C1", "LightWareI2C", 7), ("CAN1", "DroneCAN", 24)],
)
@pytest.mark.parametrize("template", TEMPLATES)
def test_non_serial_rangefinder_removes_serial_settings(
    template: str, connection: str, protocol: str, type_number: int
) -> None:
    """
    A sensor that does not use a serial port leaves no serial settings behind.

    GIVEN: An I2C or CAN rangefinder
    WHEN: The user opens the rangefinder step
    THEN: RNGFND1_TYPE matches the sensor and the step sets no serial port parameter
    """
    values = step_parameters(template, (connection, protocol))

    assert values["RNGFND1_TYPE"] == type_number
    assert serial_values(values) == {}


def test_pwm_rangefinder_type_is_left_alone() -> None:
    """
    PWM names two different type numbers, so the step does not choose one.

    GIVEN: A PWM rangefinder on a Plane whose file stores another type number
    WHEN: The user opens the rangefinder step
    THEN: RNGFND1_TYPE keeps the stored value
    """
    stored = step_parameters("normal_plane", None)["RNGFND1_TYPE"]

    assert step_parameters("normal_plane", ("PWM", "PWM"))["RNGFND1_TYPE"] == stored
