#!/usr/bin/env python3
"""
Check that the range finder step follows the Rangefinder connection chosen in the component editor.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2026 ArduPilot Methodic Configurator contributors

SPDX-License-Identifier: GPL-3.0-or-later
"""

import json
from copy import deepcopy
from itertools import product
from pathlib import Path
from typing import cast
from unittest.mock import MagicMock

import pytest

from ardupilot_methodic_configurator.backend_filesystem import LocalFilesystem
from ardupilot_methodic_configurator.backend_filesystem_configuration_steps import ConfigurationSteps
from ardupilot_methodic_configurator.data_model_par_dict import Par, ParDict
from ardupilot_methodic_configurator.data_model_parameter_editor import ParameterEditor

# pylint: disable=too-many-lines

VEHICLE_TEMPLATES_DIR = Path(__file__).resolve().parent.parent / "ardupilot_methodic_configurator" / "vehicle_templates"
# (vehicle type, template, range finder step)
PLANE_EXAMPLE = ("ArduPlane", "normal_plane", "62_range_finder.param")
CASES = (
    ("ArduPlane", "empty_4.7.x", "62_range_finder.param"),
    PLANE_EXAMPLE,
    ("ArduCopter", "empty_4.7.x", "62_range_finder.param"),
    ("ArduCopter", "ReadyToSkyZD550", "62_range_finder.param"),
    ("Rover", "Carisma_SCA-1E", "62_range_finder.param"),
)
CASE_IDS = [f"{case[0]}-{case[1]}" for case in CASES]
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


def open_step(case: tuple[str, str, str], rangefinder: tuple[str, str] | None) -> ParameterEditor:
    """
    Open the range finder step of a vehicle template in the parameter editor.

    rangefinder is (connection type, protocol), or None for a project without a Rangefinder component.
    """
    vehicle_type, template, step = case
    template_dir = str(VEHICLE_TEMPLATES_DIR / vehicle_type / template)
    # pylint: disable=duplicate-code
    filesystem = LocalFilesystem(
        template_dir,
        vehicle_type,
        "4.7.0",
        allow_editing_template_files=False,
        save_component_to_system_templates=False,
        load_project=False,
    )
    # pylint: enable=duplicate-code
    ConfigurationSteps.re_init(filesystem, template_dir, vehicle_type)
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
    flight_controller.master = None
    flight_controller.fc_parameters = {}
    editor = ParameterEditor(step, flight_controller, filesystem)
    errors, _infos = editor._repopulate_configuration_step_parameters()  # pylint: disable=protected-access

    assert not errors
    return editor


def set_flight_controller(editor: ParameterEditor, *, connected: bool) -> None:
    """Connect a flight controller that has the Rangefinder protocol on SERIAL1, or none."""
    flight_controller = cast("MagicMock", editor._flight_controller)  # pylint: disable=protected-access
    flight_controller.master = MagicMock() if connected else None
    flight_controller.fc_parameters = (
        {f"SERIAL{port}_PROTOCOL": 9.0 if port == 1 else -1.0 for port in range(1, 9)} if connected else {}
    )


def load_step(
    editor: ParameterEditor, filename: str | None = None, *, mode: str = "normal", confirm: MagicMock | None = None
) -> None:
    """Load a step the way the application does when the user selects it."""
    editor.handle_param_file_change_workflow(
        filename or editor.current_file,
        forced=True,
        gui_complexity=mode,
        auto_open_documentation=False,
        handle_imu_temp_cal=MagicMock(),
        handle_copy_fc_values=MagicMock(return_value="deferred"),
        handle_upload_file=MagicMock(),
        ask_confirmation=confirm or MagicMock(return_value=False),
        show_error=MagicMock(),
        show_info=MagicMock(),
    )


def move_rangefinder(editor: ParameterEditor, connection: str, protocol: str, *, disable_old_port: bool = True) -> str:
    """Change the connection like the step does after the user accepts it, and return the old connection."""
    proposed = project_components(editor)
    proposed["Rangefinder"] = {
        "Product": {"Manufacturer": "", "Model": ""},
        "FC Connection": {"Type": connection, "Protocol": protocol},
    }
    change = editor.preview_connection_change(proposed)
    assert change is not None
    assert change.old or not change.will_rename, "the application refuses this change"
    assert not change.conflicts
    editor.update_vehicle_components(proposed)
    editor.rebuild_current_step_parameters()
    if change.previous_serial is not None:
        assert change.previous_serial.can_disable
        assert editor.retire_serial_protocol(change.old, change.previous_serial.protocol, disable=disable_old_port)
    return change.old


def save_and_reopen(editor: ParameterEditor, monkeypatch: pytest.MonkeyPatch) -> dict[str, float]:
    """Save the step without writing to the template, open it again and return its serial settings."""
    monkeypatch.setattr(editor._local_filesystem, "export_to_param", MagicMock())  # pylint: disable=protected-access
    editor._export_current_file(annotate_doc=False)  # pylint: disable=protected-access
    load_step(editor)
    return serial_values({name: row.get_new_value() for name, row in editor.current_step_parameters.items()})


def step_parameters(case: tuple[str, str, str], rangefinder: tuple[str, str] | None) -> dict[str, float]:
    """Return the values that the range finder step would offer."""
    return {
        name: parameter.get_new_value() for name, parameter in open_step(case, rangefinder).current_step_parameters.items()
    }


def project_components(editor: ParameterEditor, *, copy: bool = True) -> dict:
    data = editor._local_filesystem.vehicle_components_fs.data  # pylint: disable=protected-access
    assert data is not None
    return deepcopy(data["Components"]) if copy else data["Components"]


def serial_values(values: dict[str, float]) -> dict[str, float]:
    return {name: value for name, value in values.items() if name in SERIAL_NAMES}


@pytest.mark.parametrize("case", CASES, ids=CASE_IDS)
def test_project_without_a_rangefinder_component_keeps_the_file_values(case: tuple[str, str, str]) -> None:
    """
    Existing projects are not changed.

    GIVEN: A project whose components have no Rangefinder
    WHEN: The user opens the rangefinder step
    THEN: The step offers exactly the values stored in its file, without errors
    """
    file_values = {}
    for line in VEHICLE_TEMPLATES_DIR.joinpath(*case).read_text(encoding="utf-8").splitlines():
        name, value = line.split(",", maxsplit=1)
        file_values[name] = float(value.partition("#")[0])

    assert step_parameters(case, None) == file_values


@pytest.mark.parametrize("case", CASES, ids=CASE_IDS)
def test_unconfigured_rangefinder_changes_nothing(case: tuple[str, str, str]) -> None:
    """
    A Rangefinder set to None does not switch a sensor off.

    GIVEN: A project whose Rangefinder component is set to None
    WHEN: The user opens the rangefinder step
    THEN: The step offers the same values as without the component
    """
    assert step_parameters(case, ("None", "None")) == step_parameters(case, None)


@pytest.mark.parametrize("case", CASES, ids=CASE_IDS)
@pytest.mark.parametrize("port", ["SERIAL1", "SERIAL4"])
def test_serial_rangefinder_sets_type_and_protocol_on_the_chosen_port(case: tuple[str, str, str], port: str) -> None:
    """
    A serial rangefinder configures the port the user picked.

    GIVEN: A serial rangefinder connected to a serial port
    WHEN: The user opens the rangefinder step
    THEN: RNGFND1_TYPE matches the sensor and only the chosen port is set to the Rangefinder protocol
    """
    values = step_parameters(case, (port, "LightWareSerial"))

    assert values["RNGFND1_TYPE"] == 8
    assert values[f"{port}_PROTOCOL"] == 9
    assert {name for name in serial_values(values) if not name.startswith(f"{port}_")} == set()


@pytest.mark.parametrize("case", [CASES[0], CASES[2], CASES[-1]], ids=["Plane", "Copter", "Rover"])
def test_serial_port_without_a_sensor_is_not_assigned_to_the_rangefinder(case: tuple[str, str, str]) -> None:
    """
    An incomplete rangefinder selection does not change a serial port.

    GIVEN: A serial port was chosen, but no sensor yet
    WHEN: The user opens the rangefinder step
    THEN: The step offers the same values as without the component
    """
    assert step_parameters(case, ("SERIAL4", "None")) == step_parameters(case, None)


def test_moving_the_example_rangefinder_moves_its_baud_rate() -> None:
    """
    The baud rate follows the rangefinder to another port.

    GIVEN: The normal_plane example, whose rangefinder file settings are on SERIAL1
    WHEN: The user moves the rangefinder to SERIAL4 and opens the step
    THEN: The stored baud rate moves to SERIAL4 and nothing is left on SERIAL1
    """
    values = step_parameters(PLANE_EXAMPLE, ("SERIAL4", "LightWareSerial"))

    assert serial_values(values) == {"SERIAL4_BAUD": 9, "SERIAL4_PROTOCOL": 9}


@pytest.mark.parametrize(
    ("connection", "protocol", "type_number"),
    [("I2C1", "LightWareI2C", 7), ("CAN1", "DroneCAN", 24)],
)
@pytest.mark.parametrize("case", CASES, ids=CASE_IDS)
def test_non_serial_rangefinder_keeps_the_serial_settings_of_the_file(
    case: tuple[str, str, str], connection: str, protocol: str, type_number: int
) -> None:
    """
    A sensor that does not use a serial port adds and removes no serial settings.

    The file can hold a port that the user disabled, or the port of a second rangefinder.

    GIVEN: An I2C or CAN rangefinder
    WHEN: The user opens the rangefinder step
    THEN: RNGFND1_TYPE matches the sensor and the serial port parameters are those of the file
    """
    values = step_parameters(case, (connection, protocol))

    assert values["RNGFND1_TYPE"] == type_number
    assert serial_values(values) == serial_values(step_parameters(case, None))


@pytest.mark.parametrize("case", CASES, ids=CASE_IDS)
def test_can_rangefinder_keeps_custom_can_rows(case: tuple[str, str, str]) -> None:
    """
    Keep the CAN port and driver settings when selecting a CAN rangefinder.

    GIVEN: A rangefinder step with CAN2 assigned to driver 1
    WHEN: The user selects CAN2 in the step and then reopens it
    THEN: The CAN parameters keep their names and values
    """
    editor = open_step(case, ("CAN1", "DroneCAN"))
    can_values = {"CAN_P1_DRIVER": 0.0, "CAN_P2_DRIVER": 1.0, "CAN_D1_PROTOCOL": 1.0}
    rows = editor._local_filesystem.file_parameters[editor.current_file]  # pylint: disable=protected-access
    rows.update({name: Par(value) for name, value in can_values.items()})

    load_step(editor)
    move_rangefinder(editor, "CAN2", "DroneCAN")
    for reopen in (False, True):
        if reopen:
            load_step(editor)
        values = {name: row.get_new_value() for name, row in editor.current_step_parameters.items() if name.startswith("CAN_")}
        assert values == can_values


@pytest.mark.parametrize("case", CASES, ids=CASE_IDS)
def test_pwm_rangefinder_type_is_left_alone(case: tuple[str, str, str]) -> None:
    """
    PWM names two different type numbers, so the step does not choose one.

    GIVEN: A PWM rangefinder in a project whose file stores another type number
    WHEN: The user opens the rangefinder step
    THEN: RNGFND1_TYPE keeps the stored value
    """
    stored = step_parameters(case, None)["RNGFND1_TYPE"]

    assert step_parameters(case, ("PWM", "PWM"))["RNGFND1_TYPE"] == stored


@pytest.mark.parametrize("case", CASES, ids=CASE_IDS)
def test_moving_a_saved_rangefinder_offers_to_disable_the_old_port(case: tuple[str, str, str]) -> None:
    """
    The old port does not keep the Rangefinder protocol unnoticed.

    ArduPilot gives the first port with protocol 9 to RNGFND1, so a forgotten lower port would win.

    GIVEN: A saved project with a serial rangefinder on SERIAL7, a port that no other component uses
    WHEN: The user moves the rangefinder to SERIAL8
    THEN: The change reports the old port with its protocol 9, so that the user is asked to disable it
    """
    editor = open_step(case, ("SERIAL7", "LightWareSerial"))
    for name, component in project_components(editor, copy=False).items():
        connection = component.get("FC Connection", {})
        if name != "Rangefinder" and connection.get("Type") == "SERIAL7":
            connection["Type"] = "None"
    editor._flight_controller.fc_parameters = {"SERIAL7_PROTOCOL": 9}  # pylint: disable=protected-access
    proposed = project_components(editor)
    proposed["Rangefinder"]["FC Connection"]["Type"] = "SERIAL8"

    change = editor.preview_connection_change(proposed)

    assert change is not None
    assert (change.old, change.new) == ("SERIAL7", "SERIAL8")
    assert change.previous_serial is not None
    assert change.previous_serial.protocol.value == 9
    assert change.previous_serial.can_disable


@pytest.mark.parametrize("fc_connected", [True, False])
@pytest.mark.parametrize(("disable_old_port", "old_protocol"), [(True, -1), (False, 9)])
def test_old_port_choice_survives_a_change_to_a_non_serial_sensor(
    disable_old_port: bool, old_protocol: int, fc_connected: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    The answer about the old port is not lost when the step is opened again.

    GIVEN: The normal_plane example with its rangefinder on SERIAL1 and another one on SERIAL2
    WHEN: The user changes to an I2C sensor, answers the question about SERIAL1, saves and reopens the step
    THEN: SERIAL1 is still disabled or kept as chosen, and SERIAL2 is unchanged
    WHEN: The user then moves to SERIAL5, saves and reopens the step
    THEN: SERIAL5 is assigned and the two other ports are still unchanged
    """
    editor = open_step(PLANE_EXAMPLE, ("SERIAL1", "LightWareSerial"))
    set_flight_controller(editor, connected=fc_connected)
    editor._local_filesystem.file_parameters[editor.current_file]["SERIAL2_PROTOCOL"] = Par(9.0)  # pylint: disable=protected-access
    load_step(editor)

    assert move_rangefinder(editor, "I2C1", "LightWareI2C", disable_old_port=disable_old_port) == "SERIAL1"
    saved = save_and_reopen(editor, monkeypatch)

    assert saved == {"SERIAL1_BAUD": 9, "SERIAL1_PROTOCOL": old_protocol, "SERIAL2_PROTOCOL": 9}

    move_rangefinder(editor, "SERIAL5", "LightWareSerial")
    saved = save_and_reopen(editor, monkeypatch)

    assert saved == {"SERIAL1_PROTOCOL": old_protocol, "SERIAL2_PROTOCOL": 9, "SERIAL5_BAUD": 9, "SERIAL5_PROTOCOL": 9}


@pytest.mark.parametrize("rangefinder", [None, ("None", "None")], ids=["no component", "None"])
@pytest.mark.parametrize("through_i2c", [False, True])
@pytest.mark.parametrize("fc_connected", [True, False])
def test_first_connection_change_finds_the_port_in_the_step_file(
    rangefinder: tuple[str, str] | None, through_i2c: bool, fc_connected: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    The port that the step file gives to the rangefinder is the old port.

    ArduPilot uses the first port with protocol 9, so SERIAL1 would win over the new port if it were forgotten.

    GIVEN: The normal_plane example, whose step file uses SERIAL1 although the component is not configured
    WHEN: The user moves the rangefinder to SERIAL5, directly or through an I2C sensor
    THEN: The change is accepted and offers to disable SERIAL1, which is still disabled after reopening the step
    """
    editor = open_step(PLANE_EXAMPLE, rangefinder)
    set_flight_controller(editor, connected=fc_connected)
    load_step(editor)

    if through_i2c:
        assert move_rangefinder(editor, "I2C1", "LightWareI2C") == "SERIAL1"
        save_and_reopen(editor, monkeypatch)
        move_rangefinder(editor, "SERIAL5", "LightWareSerial")
    else:
        assert move_rangefinder(editor, "SERIAL5", "LightWareSerial") == "SERIAL1"
    saved = save_and_reopen(editor, monkeypatch)

    assert saved == {"SERIAL1_PROTOCOL": -1, "SERIAL5_BAUD": 9, "SERIAL5_PROTOCOL": 9}


@pytest.mark.parametrize("rangefinder", [None, ("None", "None")], ids=["no component", "None"])
def test_leaving_the_connection_unset_is_not_a_change(rangefinder: tuple[str, str] | None) -> None:
    """
    Touching the connection field without choosing anything asks nothing.

    GIVEN: The normal_plane example, whose step file uses SERIAL1 although the component is not configured
    WHEN: The inline editor reports its unset connection
    THEN: It is not a connection change, so nobody is asked to disable SERIAL1
    """
    editor = open_step(PLANE_EXAMPLE, rangefinder)
    load_step(editor)
    proposed = project_components(editor)
    proposed["Rangefinder"] = {"FC Connection": {"Type": "None", "Protocol": "None"}}

    assert editor.preview_connection_change(proposed) is None


@pytest.mark.parametrize(("disable_old_port", "old_protocol"), [(True, -1), (False, 9)])
def test_old_port_choice_survives_a_move_in_the_separate_component_editor(
    disable_old_port: bool, old_protocol: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    The separate component editor window does not undo the answer given in the step.

    GIVEN: A rangefinder that was moved from SERIAL1 to I2C in the step, with an answer about SERIAL1
    WHEN: The separate component editor moves it to SERIAL5 and the step is opened
    THEN: SERIAL1 is still disabled or kept as chosen, and only its baud rate moves to SERIAL5
    """
    editor = open_step(PLANE_EXAMPLE, ("SERIAL1", "LightWareSerial"))
    set_flight_controller(editor, connected=True)
    load_step(editor)
    move_rangefinder(editor, "I2C1", "LightWareI2C", disable_old_port=disable_old_port)
    save_and_reopen(editor, monkeypatch)

    project_components(editor, copy=False)["Rangefinder"]["FC Connection"] = {"Type": "SERIAL5", "Protocol": "LightWareSerial"}
    load_step(editor)
    saved = save_and_reopen(editor, monkeypatch)

    assert saved == {"SERIAL1_PROTOCOL": old_protocol, "SERIAL5_BAUD": 9, "SERIAL5_PROTOCOL": 9}


@pytest.mark.parametrize("inline", [True, False], ids=["in the step", "in the component editor"])
def test_first_rangefinder_does_not_take_the_port_of_the_second(inline: bool, monkeypatch: pytest.MonkeyPatch) -> None:
    """
    Serial settings of another rangefinder stay where they are.

    GIVEN: A step file with an I2C rangefinder and the SERIAL2 port of a second, serial rangefinder
    WHEN: The first rangefinder is moved to SERIAL5, in the step or in the separate component editor
    THEN: SERIAL5 is assigned and SERIAL2 keeps its settings
    """
    editor = open_step(("ArduCopter", "empty_4.7.x", "62_range_finder.param"), ("I2C1", "LightWareI2C"))
    set_flight_controller(editor, connected=False)
    rows = editor._local_filesystem.file_parameters[editor.current_file]  # pylint: disable=protected-access
    rows["RNGFND1_TYPE"] = Par(7.0)
    rows["SERIAL2_BAUD"] = Par(115.0)
    rows["SERIAL2_PROTOCOL"] = Par(9.0)
    load_step(editor)

    if inline:
        move_rangefinder(editor, "SERIAL5", "LightWareSerial")
    else:
        moved = {"Type": "SERIAL5", "Protocol": "LightWareSerial"}
        project_components(editor, copy=False)["Rangefinder"]["FC Connection"] = moved
        load_step(editor)
    saved = save_and_reopen(editor, monkeypatch)

    assert saved == {"SERIAL2_BAUD": 115, "SERIAL2_PROTOCOL": 9, "SERIAL5_PROTOCOL": 9}


def test_port_of_a_second_rangefinder_is_not_the_old_port() -> None:
    """
    A Rangefinder port next to a non-serial first sensor is not offered for disabling.

    GIVEN: A step file with an I2C rangefinder and the SERIAL2 port of a second one, and no configured component
    WHEN: The user selects SERIAL5 for the first rangefinder
    THEN: No old port is reported and SERIAL2 is not renamed
    """
    editor = open_step(("ArduCopter", "empty_4.7.x", "62_range_finder.param"), ("None", "None"))
    rows = editor._local_filesystem.file_parameters[editor.current_file]  # pylint: disable=protected-access
    rows["RNGFND1_TYPE"] = Par(7.0)
    rows["SERIAL2_PROTOCOL"] = Par(9.0)
    load_step(editor)
    proposed = project_components(editor)
    proposed["Rangefinder"]["FC Connection"] = {"Type": "SERIAL5", "Protocol": "LightWareSerial"}

    change = editor.preview_connection_change(proposed)

    assert change is not None
    assert change.previous_serial is None
    assert not change.will_rename


def test_choosing_the_port_already_in_the_step_file_does_not_offer_to_disable_it() -> None:
    """
    Selecting the port that the step file already uses only fills in the component.

    GIVEN: The normal_plane example, whose step file uses SERIAL1 although the component is not configured
    WHEN: The user selects SERIAL1
    THEN: No old port is reported and nothing is renamed
    """
    editor = open_step(PLANE_EXAMPLE, ("None", "None"))
    load_step(editor)
    proposed = project_components(editor)
    proposed["Rangefinder"]["FC Connection"] = {"Type": "SERIAL1", "Protocol": "LightWareSerial"}

    change = editor.preview_connection_change(proposed)

    assert change is not None
    assert change.previous_serial is None
    assert not change.will_rename


def test_rebuilding_an_unconfigured_step_changes_nothing() -> None:
    """
    Finding the port in the step file does not configure anything by itself.

    GIVEN: The normal_plane example, whose step file uses SERIAL1 although the component is not configured
    WHEN: The step is rebuilt without a connection change
    THEN: The step has the same values and no unsaved changes
    """
    editor = open_step(PLANE_EXAMPLE, ("None", "None"))
    load_step(editor)
    before = {name: row.get_new_value() for name, row in editor.current_step_parameters.items()}

    editor.rebuild_current_step_parameters()

    assert {name: row.get_new_value() for name, row in editor.current_step_parameters.items()} == before
    assert not editor.has_unsaved_changes()


@pytest.mark.parametrize("case", CASES, ids=CASE_IDS)
def test_rangefinder_step_can_use_the_gnss_port(case: tuple[str, str, str]) -> None:
    """
    Allow a temporary rangefinder test on the GNSS port.

    GIVEN: A project with the GNSS receiver on SERIAL3 and no rangefinder
    WHEN: The user connects the rangefinder to SERIAL3
    THEN: The step stages the rangefinder protocol and preserves the GNSS connection
    """
    editor = open_step(case, ("None", "None"))
    project_components(editor, copy=False)["GNSS Receiver"]["FC Connection"]["Type"] = "SERIAL3"
    move_rangefinder(editor, "SERIAL3", "LightWareSerial")

    assert editor.current_step_parameters["SERIAL3_PROTOCOL"].get_new_value() == 9
    assert project_components(editor)["GNSS Receiver"]["FC Connection"]["Type"] == "SERIAL3"


@pytest.mark.parametrize("vehicle_type", ["ArduCopter", "ArduPlane", "Rover"])
def test_skipping_the_analytical_pid_optimization_leads_to_the_range_finder_step(vehicle_type: str) -> None:
    """
    The range finder step does not belong to the analytical PID optimization.

    GIVEN: The packaged configuration steps of a vehicle
    WHEN: The user skips the optional analytical PID optimization
    THEN: The next phase starts with the range finder step, and the jump leads there
    """
    configuration = VEHICLE_TEMPLATES_DIR.parent / f"configuration_steps_{vehicle_type}.json"
    data = json.loads(configuration.read_text(encoding="utf-8"))

    assert data["phases"]["Analytical PID optimization"]["start"] < 62
    assert data["phases"]["Position controller tuning"]["start"] == 62
    assert list(data["steps"]["52_barometer_compensation.param"]["jump_possible"]) == ["62_range_finder.param"]


@pytest.mark.parametrize(
    ("template", "port", "protocol", "sensor_type"),
    [("ReadyToSkyZD550", "I2C1", "TeraRangerI2C", 14), ("TarotFY680Hexacopter", "other", "MAVLink", 10)],
)
def test_copter_template_rangefinder_matches_its_first_sensor(
    template: str, port: str, protocol: str, sensor_type: int
) -> None:
    """GIVEN an active template sensor, WHEN reading its component, THEN the protocol matches the step."""
    folder = VEHICLE_TEMPLATES_DIR / "ArduCopter" / template
    components = json.loads((folder / "vehicle_components.json").read_text(encoding="utf-8"))["Components"]
    assert components["Rangefinder"]["FC Connection"] == {"Type": port, "Protocol": protocol}
    rows = ParDict.from_file(str(folder / "62_range_finder.param"))
    assert rows["RNGFND1_TYPE"].value == sensor_type


@pytest.mark.parametrize("mode", ["simple", "normal"])
@pytest.mark.parametrize(
    ("project", "component", "expected"),
    [
        (("ArduCopter", "ReadyToSkyZD550"), None, "62_range_finder.param"),
        (("ArduCopter", "TarotFY680Hexacopter"), None, "62_range_finder.param"),
        (("ArduCopter", "empty_4.7.x"), ("SERIAL5", "LightWareSerial"), "62_range_finder.param"),
        (("ArduCopter", "empty_4.7.x"), ("None", "None"), "70_everyday_use.param"),
        (("ArduPlane", "empty_4.7.x"), ("SERIAL5", "LightWareSerial"), "62_range_finder.param"),
        (("ArduPlane", "empty_4.7.x"), ("None", "None"), "70_everyday_use.param"),
        (("Rover", "empty_4.7.x"), ("SERIAL5", "LightWareSerial"), "62_range_finder.param"),
        (("Rover", "empty_4.7.x"), ("None", "None"), "70_everyday_use.param"),
    ],
)
def test_shortcut_visits_configured_rangefinders_before_everyday_use(
    mode: str,
    project: tuple[str, str],
    component: tuple[str, str] | None,
    expected: str,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """
    Keep the configured rangefinder on the shortcut to everyday use.

    GIVEN: A vehicle with a rangefinder in the file, in the component editor, or neither
    WHEN: The user takes the step 35 shortcut or simple mode takes it automatically
    THEN: Only configured sensors get a stop at step 62 before step 70
    """
    editor = open_step((*project, "62_range_finder.param"), component)
    monkeypatch.setattr(editor, "open_documentation_in_browser", MagicMock())
    confirm = MagicMock(return_value=True)
    load_step(editor, "35_inflight_magnetometer_fit_setup.param", mode=mode, confirm=confirm)

    assert editor.current_file == expected
    if mode == "simple":
        confirm.assert_not_called()
    else:
        assert expected in confirm.call_args.args[1]
    if expected == "62_range_finder.param":
        assert editor.current_step_parameters["RNGFND1_TYPE"].get_new_value() > 0
        assert editor.get_next_non_optional_file(gui_complexity=mode) == "70_everyday_use.param"


def test_copter_shortcut_continuation_applies_only_to_the_accepted_jump() -> None:
    """
    Preserve the shortcut during a reload and clear it after leaving the intermediate stop.

    GIVEN: The user accepts the shortcut from step 35 and reloads the rangefinder step
    WHEN: The user advances to everyday use and later takes the step 52 shortcut
    THEN: Only the first visit continues directly to everyday use
    """
    editor = open_step(("ArduCopter", "ReadyToSkyZD550", "62_range_finder.param"), None)
    load_step(editor, "35_inflight_magnetometer_fit_setup.param", confirm=MagicMock(return_value=True))
    load_step(editor)
    assert editor.get_next_non_optional_file(gui_complexity="normal") == "70_everyday_use.param"

    load_step(editor, "70_everyday_use.param")
    load_step(editor, "52_barometer_compensation.param", confirm=MagicMock(return_value=True))

    assert editor.current_file == "62_range_finder.param"
    assert editor.get_next_non_optional_file(gui_complexity="normal") == "64_position_controller.param"


def test_declining_copter_shortcut_keeps_position_tuning_after_rangefinder() -> None:
    """GIVEN a configured Copter, WHEN declining the shortcut, THEN normal step navigation remains available."""
    editor = open_step(("ArduCopter", "ReadyToSkyZD550", "62_range_finder.param"), None)
    step = "35_inflight_magnetometer_fit_setup.param"

    load_step(editor, step)
    assert editor.current_file == step
    load_step(editor, "62_range_finder.param")
    assert editor.get_next_non_optional_file(gui_complexity="normal") == "64_position_controller.param"


@pytest.mark.parametrize("vehicle_type", ["ArduCopter", "Rover"])
def test_every_template_sets_the_rangefinder_only_in_its_range_finder_step(vehicle_type: str) -> None:
    """
    New projects have one place for the rangefinder type.

    GIVEN: All templates of a vehicle that got the new step
    WHEN: Their step files are inspected
    THEN: The range finder step has RNGFND1_TYPE and no earlier step sets a rangefinder parameter
    """
    projects = [path.parent for path in (VEHICLE_TEMPLATES_DIR / vehicle_type).rglob("vehicle_components.json")]
    assert projects
    for project in projects:
        assert "RNGFND1_TYPE" in ParDict.from_file(str(project / "62_range_finder.param")), project
        for path in project.glob("*.param"):
            if "00_default.param" < path.name < "62_range_finder.param":
                assert not [name for name in ParDict.from_file(str(path)) if name.startswith("RNGFND")], path


@pytest.mark.parametrize("disable_old_port", [True, False])
def test_keeping_the_old_port_warns_that_ardupilot_would_still_use_it(disable_old_port: bool) -> None:
    """
    Moving to a higher port without disabling the old one is reported.

    GIVEN: A serial rangefinder on SERIAL2
    WHEN: The user moves it to SERIAL5 and disables or keeps SERIAL2
    THEN: Only keeping it gives a warning, and it is given once
    """
    editor = open_step(("ArduCopter", "empty_4.7.x", "62_range_finder.param"), ("SERIAL2", "LightWareSerial"))
    set_flight_controller(editor, connected=False)
    rows = editor._local_filesystem.file_parameters[editor.current_file]  # pylint: disable=protected-access
    rows["RNGFND1_TYPE"] = Par(8.0)
    rows["SERIAL2_PROTOCOL"] = Par(9.0)
    load_step(editor)

    move_rangefinder(editor, "SERIAL5", "LightWareSerial", disable_old_port=disable_old_port)

    assert ["SERIAL2_PROTOCOL" in message for _title, message in editor.new_final_row_infos()] == (
        [] if disable_old_port else [True]
    )
    assert editor.new_final_row_infos() == []


def choose_in_component_editor(editor: ParameterEditor, connection: str, protocol: str) -> None:
    """Change the component like the separate component editor window does, then open the step."""
    selected = {"Type": connection, "Protocol": protocol}
    project_components(editor, copy=False)["Rangefinder"] = {"FC Connection": selected}
    load_step(editor)


@pytest.mark.parametrize("inline", [True, False], ids=["in the step", "in the component editor"])
def test_port_in_a_step_with_a_disabled_first_rangefinder_belongs_to_another_one(
    inline: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    RNGFND1_TYPE 0 means that no port in the step is the first rangefinder's port.

    GIVEN: A step with RNGFND1_TYPE 0 and the SERIAL2 port of a second rangefinder
    WHEN: The user adds the first rangefinder on SERIAL5
    THEN: SERIAL5 is assigned and SERIAL2 keeps its settings
    """
    editor = open_step(("ArduCopter", "empty_4.7.x", "62_range_finder.param"), None)
    set_flight_controller(editor, connected=False)
    rows = editor._local_filesystem.file_parameters[editor.current_file]  # pylint: disable=protected-access
    rows["RNGFND1_TYPE"] = Par(0.0)
    rows["SERIAL2_BAUD"] = Par(115.0)
    rows["SERIAL2_PROTOCOL"] = Par(9.0)
    load_step(editor)

    if inline:
        move_rangefinder(editor, "SERIAL5", "LightWareSerial")
    else:
        choose_in_component_editor(editor, "SERIAL5", "LightWareSerial")

    assert save_and_reopen(editor, monkeypatch) == {"SERIAL2_BAUD": 115, "SERIAL2_PROTOCOL": 9, "SERIAL5_PROTOCOL": 9}


@pytest.mark.parametrize("late_read", [False, True])
def test_rangefinder_baud_follows_the_component_after_a_partial_download(
    monkeypatch: pytest.MonkeyPatch, late_read: bool
) -> None:
    """
    A late protocol read moves the baud rate just like a complete download.

    GIVEN: The plane has a rangefinder on SERIAL1 and the component editor moves it to SERIAL5
    WHEN: The controller reports the unused destination protocol at load or during the presence check
    THEN: The saved baud rate moves to SERIAL5 in either case
    """
    editor = open_step(PLANE_EXAMPLE, ("SERIAL1", "LightWareSerial"))
    set_flight_controller(editor, connected=True)
    if late_read:
        del editor.fc_parameters["SERIAL5_PROTOCOL"]
    choose_in_component_editor(editor, "SERIAL5", "LightWareSerial")
    if late_read:
        editor.fc_parameters["SERIAL5_PROTOCOL"] = -1.0
        editor.rebuild_current_step_parameters()

    assert save_and_reopen(editor, monkeypatch) == {"SERIAL5_PROTOCOL": 9, "SERIAL5_BAUD": 9}


def test_disabled_old_port_stays_disabled_when_the_new_port_is_read_later(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    The row that disables the old port is never moved to the new port.

    GIVEN: A rangefinder that was moved from SERIAL2 to I2C with SERIAL2 disabled, and saved
    WHEN: The component editor selects SERIAL5 and the flight controller reports SERIAL5_PROTOCOL after the step is opened
    THEN: SERIAL2 stays disabled, and SERIAL5 gets its other settings and the protocol
    """
    editor = open_step(("ArduCopter", "empty_4.7.x", "62_range_finder.param"), ("SERIAL2", "LightWareSerial"))
    set_flight_controller(editor, connected=True)
    fc_parameters = {"RNGFND1_TYPE": 8.0, "SERIAL2_BAUD": 115.0, "SERIAL2_PROTOCOL": 9.0}
    cast("MagicMock", editor._flight_controller).fc_parameters = fc_parameters  # pylint: disable=protected-access
    rows = editor._local_filesystem.file_parameters[editor.current_file]  # pylint: disable=protected-access
    rows["RNGFND1_TYPE"] = Par(8.0)
    rows["SERIAL2_BAUD"] = Par(115.0)
    rows["SERIAL2_PROTOCOL"] = Par(9.0)
    load_step(editor)
    move_rangefinder(editor, "I2C1", "LightWareI2C")
    save_and_reopen(editor, monkeypatch)

    choose_in_component_editor(editor, "SERIAL5", "LightWareSerial")
    fc_parameters["SERIAL5_PROTOCOL"] = -1.0
    editor.rebuild_current_step_parameters()

    assert save_and_reopen(editor, monkeypatch) == {"SERIAL2_PROTOCOL": -1, "SERIAL5_BAUD": 115, "SERIAL5_PROTOCOL": 9}


def test_settings_return_to_a_port_that_was_disabled(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    A row that only disables a port does not count as the rangefinder's settings.

    GIVEN: A rangefinder that was moved from SERIAL1 to SERIAL5 with SERIAL1 disabled, and saved
    WHEN: The component editor selects SERIAL1 again
    THEN: SERIAL1 is enabled and gets the baud rate back
    """
    editor = open_step(PLANE_EXAMPLE, None)
    set_flight_controller(editor, connected=False)
    load_step(editor)
    baud = editor.current_step_parameters["SERIAL1_BAUD"].get_new_value()
    move_rangefinder(editor, "SERIAL5", "TeraRangerSerial")
    assert save_and_reopen(editor, monkeypatch) == {"SERIAL1_PROTOCOL": -1, "SERIAL5_BAUD": baud, "SERIAL5_PROTOCOL": 9}

    choose_in_component_editor(editor, "SERIAL1", "TeraRangerSerial")

    saved = save_and_reopen(editor, monkeypatch)
    assert (saved["SERIAL1_PROTOCOL"], saved["SERIAL1_BAUD"]) == (9, baud)
    assert "SERIAL5_BAUD" not in saved


def test_step_warns_when_the_flight_controller_still_uses_the_old_port() -> None:
    """
    A move in the separate component editor does not ask about the old port, so the step reports it.

    GIVEN: A flight controller with the Rangefinder protocol on SERIAL1
    WHEN: The component editor moves the rangefinder to SERIAL5
    THEN: Opening the step warns that ArduPilot would still use SERIAL1
    """
    editor = open_step(PLANE_EXAMPLE, ("SERIAL1", "TeraRangerSerial"))
    set_flight_controller(editor, connected=True)

    choose_in_component_editor(editor, "SERIAL5", "TeraRangerSerial")

    infos = dict(editor._step_ui_messages[1])  # pylint: disable=protected-access
    assert "SERIAL1_PROTOCOL" in infos["Rangefinder Configuration Warning"]


@pytest.mark.parametrize(
    ("first_baud", "second_rows"),
    [
        (115, {"SERIAL4_PROTOCOL": 9, "SERIAL4_BAUD": 57}),
        (115, {"SERIAL7_PROTOCOL": 9}),
        (None, {"SERIAL4_PROTOCOL": 9, "SERIAL4_BAUD": 57}),
        (None, {"SERIAL7_PROTOCOL": 9}),
    ],
)
def test_every_pair_of_moves_keeps_the_serial_settings_consistent(
    first_baud: float | None, second_rows: dict[str, float], monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    No order of moves mixes up the serial ports.

    GIVEN: A rangefinder on SERIAL5 and a second one on a lower or a higher port, with or without baud rates
    WHEN: The first one is moved twice, in the step (disabling the old port or not) or in the component editor
    THEN: The selected port has the protocol and the first sensor's baud rate, which is never lost
    AND: The second sensor's port is unchanged, and a disabled port stays disabled until it is selected again
    """
    connections = [("SERIAL2", "LightWareSerial"), ("SERIAL5", "LightWareSerial"), ("I2C1", "LightWareI2C"), ("None", "None")]
    editor = open_step(("ArduCopter", "empty_4.7.x", "62_range_finder.param"), ("SERIAL5", "LightWareSerial"))
    set_flight_controller(editor, connected=False)
    start_rows = {"RNGFND1_TYPE": 8, "SERIAL5_BAUD": first_baud, "SERIAL5_PROTOCOL": 9, **second_rows}

    for sequence in product(product(connections, ["disable", "keep", "component editor"]), repeat=2):
        editor._local_filesystem.file_parameters[editor.current_file] = ParDict(  # pylint: disable=protected-access
            {name: Par(float(value)) for name, value in start_rows.items() if value is not None}
        )
        choose_in_component_editor(editor, "SERIAL5", "LightWareSerial")
        save_and_reopen(editor, monkeypatch)
        selected, disabled = "SERIAL5", set()
        for (connection, protocol), how in sequence:
            if connection == selected:
                break
            if how == "component editor":
                choose_in_component_editor(editor, connection, protocol)
            else:
                old = move_rangefinder(editor, connection, protocol, disable_old_port=how == "disable")
                disabled |= {old} if how == "disable" and old.startswith("SERIAL") else set()
            selected = connection
            disabled.discard(selected)
            saved = save_and_reopen(editor, monkeypatch)

            assert {name: value for name, value in saved.items() if name.startswith(min(second_rows)[:8])} == second_rows, (
                sequence
            )
            baud_rows = [name for name, value in saved.items() if name.endswith("_BAUD") and value == 115]
            assert len(baud_rows) == (0 if first_baud is None else 1), sequence
            if selected.startswith("SERIAL"):
                assert baud_rows == ([] if first_baud is None else [f"{selected}_BAUD"]), sequence
                assert saved[f"{selected}_PROTOCOL"] == 9, sequence
            assert all(saved.get(f"{port}_PROTOCOL") == -1 for port in disabled), sequence


def test_user_can_return_to_a_disabled_port_after_a_non_serial_sensor(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    A disabled port can be selected again when the component editor changed to I2C in between.

    GIVEN: A rangefinder that was moved from SERIAL2 to SERIAL5 with SERIAL2 disabled, and then to I2C in the component editor
    WHEN: The user selects SERIAL2 in the step
    THEN: The change is accepted, and SERIAL2 gets the protocol and the baud rate
    """
    editor = open_step(("ArduCopter", "empty_4.7.x", "62_range_finder.param"), ("SERIAL2", "LightWareSerial"))
    set_flight_controller(editor, connected=False)
    rows = editor._local_filesystem.file_parameters[editor.current_file]  # pylint: disable=protected-access
    rows["RNGFND1_TYPE"] = Par(8.0)
    rows["SERIAL2_BAUD"] = Par(115.0)
    rows["SERIAL2_PROTOCOL"] = Par(9.0)
    load_step(editor)
    move_rangefinder(editor, "SERIAL5", "LightWareSerial")
    save_and_reopen(editor, monkeypatch)
    choose_in_component_editor(editor, "I2C1", "LightWareI2C")

    move_rangefinder(editor, "SERIAL2", "LightWareSerial")

    saved = save_and_reopen(editor, monkeypatch)
    assert (saved["SERIAL2_PROTOCOL"], saved["SERIAL2_BAUD"]) == (9, 115)


def open_copter_step(component: tuple[str, str], rows: dict[str, float], fc_parameters: dict[str, float]) -> ParameterEditor:
    """Open the ArduCopter rangefinder step with the given component, file rows and flight controller values."""
    editor = open_step(("ArduCopter", "empty_4.7.x", "62_range_finder.param"), component)
    set_flight_controller(editor, connected=bool(fc_parameters))
    cast("MagicMock", editor._flight_controller).fc_parameters = fc_parameters  # pylint: disable=protected-access
    editor._local_filesystem.file_parameters[editor.current_file] = ParDict(  # pylint: disable=protected-access
        {name: Par(float(value)) for name, value in rows.items()}
    )
    load_step(editor)
    return editor


@pytest.mark.parametrize("read_later", [False, True], ids=["all values known", "selected port is read later"])
@pytest.mark.parametrize("second_port", ["SERIAL2", "SERIAL7"])
def test_step_that_only_has_the_port_of_a_second_rangefinder_keeps_it(second_port: str, read_later: bool) -> None:
    """
    The port of a second rangefinder does not move to the first one's port when the step is opened.

    GIVEN: A flight controller with rangefinders on two ports, and a step file that only has the second one's port
    WHEN: The step is opened with the first one's port in the component, also if that port is read later
    THEN: The second port keeps its settings
    """
    rows = {f"{second_port}_PROTOCOL": 9.0, f"{second_port}_BAUD": 57.0}
    fc_parameters = {"SERIAL5_PROTOCOL": 9.0, "SERIAL5_BAUD": 115.0, **rows}
    known = {name: value for name, value in fc_parameters.items() if not (read_later and name == "SERIAL5_PROTOCOL")}

    editor = open_copter_step(("SERIAL5", "LightWareSerial"), {"RNGFND1_TYPE": 8, **rows}, known)
    cast("MagicMock", editor._flight_controller).fc_parameters = fc_parameters  # pylint: disable=protected-access
    editor.rebuild_current_step_parameters()

    values = serial_values({name: row.get_new_value() for name, row in editor.current_step_parameters.items()})
    assert values == {**rows, "SERIAL5_PROTOCOL": 9}


@pytest.mark.parametrize("read_at", ["load", "presence_check", "reconnect"])
def test_new_controller_values_prevent_moving_the_second_rangefinder(monkeypatch: pytest.MonkeyPatch, read_at: str) -> None:
    """
    A late protocol read can rule out a previously inferred port.

    GIVEN: The component is unset and only the second rangefinder's port is saved in the step
    WHEN: The controller reports the first port before the user selects it
    THEN: The step keeps the second port's protocol and baud rate even after a late read
    """
    second = {"SERIAL7_PROTOCOL": 9.0, "SERIAL7_BAUD": 57.0}
    known = {**second, "RNGFND2_TYPE": 8.0}
    if read_at == "load":
        known["SERIAL5_PROTOCOL"] = 9.0
    elif read_at == "reconnect":
        known["SERIAL5_PROTOCOL"] = -1.0
    editor = open_copter_step(("None", "None"), {"RNGFND1_TYPE": 8.0, **second}, known)
    editor.fc_parameters["SERIAL5_PROTOCOL"] = 9.0
    if read_at == "presence_check":
        editor.rebuild_current_step_parameters()

    move_rangefinder(editor, "SERIAL5", "LightWareSerial")

    assert save_and_reopen(editor, monkeypatch) == {**second, "SERIAL5_PROTOCOL": 9}


@pytest.mark.parametrize("first_type", [0.0, 7.0], ids=["disabled", "i2c"])
def test_controller_type_protects_the_second_rangefinder_when_the_step_omits_the_first_type(
    monkeypatch: pytest.MonkeyPatch, first_type: float
) -> None:
    """
    Use the controller sensor type when the step has no type row.

    GIVEN: Only the controller reports that the first sensor does not use a serial port
    WHEN: The user assigns SERIAL5 to the first sensor
    THEN: The second sensor keeps SERIAL7 and its baud rate
    """
    second = {"SERIAL7_PROTOCOL": 9.0, "SERIAL7_BAUD": 57.0}
    known = {**second, "RNGFND1_TYPE": first_type, "RNGFND2_TYPE": 8.0, "SERIAL5_PROTOCOL": -1.0}
    editor = open_copter_step(("None", "None"), second, known)

    move_rangefinder(editor, "SERIAL5", "LightWareSerial")

    assert save_and_reopen(editor, monkeypatch) == {**second, "SERIAL5_PROTOCOL": 9}


def test_several_unassigned_rangefinder_ports_are_left_alone() -> None:
    """
    The step does not guess which of several ports belongs to the first rangefinder.

    GIVEN: A step file with two serial rangefinder ports, and a component without a connection
    WHEN: The user selects a third port
    THEN: No old port is reported and nothing is renamed
    """
    rows = {"RNGFND1_TYPE": 8, "SERIAL2_PROTOCOL": 9, "SERIAL2_BAUD": 57, "SERIAL4_PROTOCOL": 9, "SERIAL4_BAUD": 115}
    editor = open_copter_step(("None", "None"), rows, {})
    proposed = project_components(editor)
    proposed["Rangefinder"]["FC Connection"] = {"Type": "SERIAL5", "Protocol": "LightWareSerial"}

    change = editor.preview_connection_change(proposed)

    assert change is not None
    assert change.previous_serial is None
    assert not change.will_rename


def test_port_of_a_second_rangefinder_stays_after_the_first_one_left_its_port(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    The only remaining Rangefinder port is not the first sensor's if the first one's port was disabled.

    GIVEN: Rangefinders on SERIAL5 and SERIAL4, and the first one was set to None in the step with SERIAL5 disabled
    WHEN: The component editor selects SERIAL2 before a sensor, and the step is opened and saved twice
    THEN: SERIAL4 keeps its settings
    """
    second_rows = {"SERIAL4_PROTOCOL": 9, "SERIAL4_BAUD": 57}
    editor = open_copter_step(("SERIAL5", "LightWareSerial"), {"RNGFND1_TYPE": 8, "SERIAL5_PROTOCOL": 9, **second_rows}, {})
    move_rangefinder(editor, "None", "None")
    save_and_reopen(editor, monkeypatch)

    choose_in_component_editor(editor, "SERIAL2", "None")
    save_and_reopen(editor, monkeypatch)

    assert save_and_reopen(editor, monkeypatch) == {**second_rows, "SERIAL5_PROTOCOL": -1}


@pytest.mark.parametrize("component", [("SERIAL5", "LightWareSerial"), ("SERIAL5", "None")])
def test_moving_onto_the_port_of_a_second_rangefinder_is_a_conflict(component: tuple[str, str]) -> None:
    """
    Two rangefinders do not end up on one port, also if the step has no baud rates.

    GIVEN: A step file with the protocol rows of two serial rangefinders
    WHEN: The user moves the first one to the port of the second one in the step
    THEN: The change has a conflict
    """
    editor = open_copter_step(component, {"RNGFND1_TYPE": 8, "SERIAL5_PROTOCOL": 9, "SERIAL7_PROTOCOL": 9}, {})
    proposed = project_components(editor)
    proposed["Rangefinder"]["FC Connection"] = {"Type": "SERIAL7", "Protocol": "LightWareSerial"}

    change = editor.preview_connection_change(proposed)

    assert change is not None
    assert change.conflicts == (("SERIAL5_PROTOCOL", "SERIAL7_PROTOCOL"),)


def test_going_back_to_a_kept_port_warns_only_if_the_other_port_is_kept_too(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    The port order is checked after the user has answered about the old port.

    GIVEN: A rangefinder that was moved from SERIAL5 to SERIAL2 and kept the protocol of SERIAL5
    WHEN: The user moves it back to SERIAL5 and disables SERIAL2
    THEN: There is no warning about SERIAL2, neither before nor after the answer
    """
    editor = open_copter_step(("SERIAL5", "LightWareSerial"), {"RNGFND1_TYPE": 8, "SERIAL5_PROTOCOL": 9}, {})
    move_rangefinder(editor, "SERIAL2", "LightWareSerial", disable_old_port=False)
    save_and_reopen(editor, monkeypatch)
    proposed = project_components(editor)
    proposed["Rangefinder"]["FC Connection"] = {"Type": "SERIAL5", "Protocol": "LightWareSerial"}
    change = editor.preview_connection_change(proposed)
    assert change is not None
    assert change.previous_serial is not None
    editor.update_vehicle_components(proposed)

    _errors, infos = editor.rebuild_current_step_parameters()
    assert editor.retire_serial_protocol(change.old, change.previous_serial.protocol, disable=True)

    assert not [title for title, _message in infos if title == "Rangefinder Configuration Warning"]
    assert editor.new_final_row_infos() == []


def test_lower_port_that_is_read_later_gives_a_warning() -> None:
    """
    The port order is checked again when more flight controller values are known.

    GIVEN: A rangefinder on SERIAL5, and a flight controller that has not reported SERIAL2 yet
    WHEN: The flight controller reports that SERIAL2 is also set to Rangefinder
    THEN: The warning about SERIAL2 is given once
    """
    editor = open_copter_step(
        ("SERIAL5", "LightWareSerial"), {"RNGFND1_TYPE": 8, "SERIAL5_PROTOCOL": 9}, {"SERIAL5_PROTOCOL": 9}
    )
    assert editor.new_final_row_infos() == []

    editor.fc_parameters["SERIAL2_PROTOCOL"] = 9.0
    editor.rebuild_current_step_parameters()

    assert ["SERIAL2" in message for _title, message in editor.new_final_row_infos()] == [True]
    assert editor.new_final_row_infos() == []


def test_port_that_the_rangefinder_left_is_remembered(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    The step file records which port was left, without showing it to the user.

    GIVEN: A rangefinder that was moved from SERIAL2 to SERIAL5 and kept the protocol of SERIAL2
    WHEN: The component editor moves it to SERIAL6, and then back to SERIAL2
    THEN: The current port is moved each time, SERIAL2 is not, and the last move is an unsaved change
    AND: The change reasons do not show the marker
    """
    editor = open_copter_step(("SERIAL2", "LightWareSerial"), {"RNGFND1_TYPE": 8, "SERIAL2_PROTOCOL": 9}, {})
    move_rangefinder(editor, "SERIAL5", "LightWareSerial", disable_old_port=False)
    assert save_and_reopen(editor, monkeypatch) == {"SERIAL2_PROTOCOL": 9, "SERIAL5_PROTOCOL": 9}
    assert not editor.has_unsaved_changes()

    choose_in_component_editor(editor, "SERIAL6", "LightWareSerial")
    assert save_and_reopen(editor, monkeypatch) == {"SERIAL2_PROTOCOL": 9, "SERIAL6_PROTOCOL": 9}

    choose_in_component_editor(editor, "SERIAL2", "LightWareSerial")
    assert editor.has_unsaved_changes()
    assert save_and_reopen(editor, monkeypatch) == {"SERIAL2_PROTOCOL": 9, "SERIAL6_PROTOCOL": 9}
    assert not editor.has_unsaved_changes()
    assert not [row.name for row in editor.current_step_parameters.values() if "@serial" in row.change_reason]
    move_rangefinder(editor, "SERIAL6", "LightWareSerial")  # the component editor left this port, so it can be selected


@pytest.mark.parametrize("content", ["[]", "null"])
def test_project_with_a_damaged_component_file_still_loads(content: str, tmp_path: Path) -> None:
    """
    A component file without an object at its root does not stop the project from loading.

    GIVEN: A vehicle_components.json that only has an empty list or null
    WHEN: The components are loaded
    THEN: No exception is raised
    """
    filesystem = open_copter_step(("None", "None"), {"RNGFND1_TYPE": 0}, {})._local_filesystem  # pylint: disable=protected-access
    (tmp_path / "vehicle_components.json").write_text(content, encoding="utf-8")

    assert not filesystem.load_vehicle_components_json_data(str(tmp_path))


def test_old_port_stays_disabled_when_the_user_changes_the_connection_twice() -> None:
    """
    The answer about the old port is kept through a second change before saving.

    GIVEN: A step file with a rangefinder on SERIAL4 that the component has just been set to
    WHEN: The user selects SERIAL2, disables SERIAL4, and then selects I2C without saving
    THEN: SERIAL4 is still disabled
    """
    editor = open_copter_step(("SERIAL4", "LightWareSerial"), {"RNGFND1_TYPE": 8, "SERIAL4_PROTOCOL": 9}, {})
    move_rangefinder(editor, "SERIAL2", "None")

    move_rangefinder(editor, "I2C1", "LightWareI2C")

    assert editor.current_step_parameters["SERIAL4_PROTOCOL"].get_new_value() == -1


def test_user_can_return_to_the_port_in_the_file_before_saving() -> None:
    """
    A port that was only left in the open step can be selected again.

    GIVEN: A step file with a rangefinder on SERIAL5, which the component editor moved to SERIAL6
    WHEN: The user selects I2C in the step and then SERIAL5 again, without saving
    THEN: The change is accepted, and SERIAL5 has the protocol and the baud rate
    """
    rows = {"RNGFND1_TYPE": 8, "SERIAL5_PROTOCOL": 9, "SERIAL5_BAUD": 115}
    editor = open_copter_step(("SERIAL5", "LightWareSerial"), rows, {})
    choose_in_component_editor(editor, "SERIAL6", "LightWareSerial")
    move_rangefinder(editor, "I2C1", "LightWareI2C")

    move_rangefinder(editor, "SERIAL5", "LightWareSerial")

    values = {name: row.get_new_value() for name, row in editor.current_step_parameters.items()}
    assert (values["SERIAL5_PROTOCOL"], values["SERIAL5_BAUD"]) == (9, 115)


def test_user_can_return_to_a_port_that_was_never_saved_as_the_current_one(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    Every port that was kept in one session can be selected again later.

    GIVEN: A rangefinder that was moved from SERIAL5 to SERIAL2 and on to SERIAL6 before saving, keeping both old ports
    WHEN: The user selects SERIAL2 after the step was saved and opened again
    THEN: The change is accepted
    """
    editor = open_copter_step(("SERIAL5", "LightWareSerial"), {"RNGFND1_TYPE": 8, "SERIAL5_PROTOCOL": 9}, {})
    move_rangefinder(editor, "SERIAL2", "LightWareSerial", disable_old_port=False)
    move_rangefinder(editor, "SERIAL6", "LightWareSerial", disable_old_port=False)
    saved = save_and_reopen(editor, monkeypatch)
    assert saved == {"SERIAL2_PROTOCOL": 9, "SERIAL5_PROTOCOL": 9, "SERIAL6_PROTOCOL": 9}

    move_rangefinder(editor, "SERIAL2", "LightWareSerial")

    assert save_and_reopen(editor, monkeypatch) == {**saved, "SERIAL6_PROTOCOL": -1}


def test_moved_settings_do_not_show_the_saved_editor_state(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    The marker of an earlier connection does not move into another port's change reason.

    GIVEN: A step that was saved with I2C selected, and whose only serial setting is the baud rate of SERIAL5
    WHEN: The user selects SERIAL2 and saves
    THEN: The baud rate is on SERIAL2, and its change reason has no marker
    """
    rows = {"RNGFND1_TYPE": 8, "SERIAL5_BAUD": 115}
    editor = open_copter_step(("SERIAL5", "None"), rows, {})
    move_rangefinder(editor, "I2C1", "LightWareI2C")
    save_and_reopen(editor, monkeypatch)
    saved_reason = editor._local_filesystem.file_parameters[editor.current_file]["SERIAL5_BAUD"].comment  # pylint: disable=protected-access
    assert "@serial_detour" in str(saved_reason)

    choose_in_component_editor(editor, "SERIAL2", "LightWareSerial")

    assert editor.current_step_parameters["SERIAL2_BAUD"].get_new_value() == 115
    assert editor.current_step_parameters["SERIAL2_BAUD"].change_reason == ""


def test_reconnect_identifies_the_old_rangefinder_port(monkeypatch: pytest.MonkeyPatch) -> None:
    """GIVEN two possible ports, WHEN a reconnect rules one out, THEN the user can disable the old port."""
    rows = {"RNGFND1_TYPE": 8.0, "SERIAL2_PROTOCOL": 9.0, "SERIAL2_BAUD": 57.0}
    editor = open_copter_step(("None", "None"), rows, {**rows, "SERIAL5_PROTOCOL": 9.0})
    editor.fc_parameters["SERIAL5_PROTOCOL"] = -1.0

    assert move_rangefinder(editor, "SERIAL5", "LightWareSerial") == "SERIAL2"
    assert save_and_reopen(editor, monkeypatch) == {"SERIAL2_PROTOCOL": -1, "SERIAL5_PROTOCOL": 9, "SERIAL5_BAUD": 57}


@pytest.mark.parametrize("first_type", [99.0, 8.000001], ids=["unknown", "fractional"])
def test_unknown_first_sensor_type_preserves_second_rangefinder_port(
    monkeypatch: pytest.MonkeyPatch, first_type: float
) -> None:
    """GIVEN an unknown first sensor, WHEN assigning it a port, THEN leave the other sensor's settings intact."""
    second = {"SERIAL7_PROTOCOL": 9.0, "SERIAL7_BAUD": 57.0}
    editor = open_copter_step(("None", "None"), {"RNGFND1_TYPE": first_type, "RNGFND2_TYPE": 8, **second}, {})

    move_rangefinder(editor, "SERIAL5", "LightWareSerial")

    assert save_and_reopen(editor, monkeypatch) == {**second, "SERIAL5_PROTOCOL": 9}
