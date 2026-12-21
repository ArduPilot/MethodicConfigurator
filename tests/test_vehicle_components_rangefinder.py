#!/usr/bin/env python3
"""
Behaviour of the Rangefinder component in the component editor data model.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2026 ArduPilot Methodic Configurator contributors

SPDX-License-Identifier: GPL-3.0-or-later
"""

import json
import logging
from pathlib import Path
from unittest.mock import patch

import pytest
from jsonschema import validate

from ardupilot_methodic_configurator.backend_filesystem import LocalFilesystem
from ardupilot_methodic_configurator.backend_filesystem_vehicle_components import VehicleComponents
from ardupilot_methodic_configurator.data_model_flight_controller_ports import CAN_PORTS, I2C_PORTS, SERIAL_PORTS
from ardupilot_methodic_configurator.data_model_rangefinder import RANGEFINDER_CAN_PROTOCOLS, RANGEFINDER_CONNECTION
from ardupilot_methodic_configurator.data_model_vehicle_components import ComponentDataModel
from ardupilot_methodic_configurator.data_model_vehicle_components_json_schema import VehicleComponentsJsonSchema

TYPE_PATH = ("Rangefinder", "FC Connection", "Type")
PROTOCOL_PATH = ("Rangefinder", "FC Connection", "Protocol")
# The first driver has the DroneCAN protocol (1), the second one the Benewake protocol (11)
TWO_CAN_DRIVERS = {"CAN_P1_DRIVER": 1, "CAN_P2_DRIVER": 2, "CAN_D1_PROTOCOL": 1, "CAN_D2_PROTOCOL": 11}


def component_model(rangefinder: tuple[str, str] | None = None, doc: dict | None = None) -> ComponentDataModel:
    """Build a Plane component model, optionally with a Rangefinder of (connection type, protocol)."""
    components: dict = {
        "Flight Controller": {"Firmware": {"Type": "ArduPlane", "Version": "4.7.0"}},
        "Battery Monitor": {"FC Connection": {"Type": "Analog", "Protocol": "Analog Voltage and Current"}},
        "GNSS Receiver": {"FC Connection": {"Type": "SERIAL3", "Protocol": "AUTO"}},
    }
    if rangefinder is not None:
        components["Rangefinder"] = {
            "Product": {"Manufacturer": "", "Model": ""},
            "FC Connection": {"Type": rangefinder[0], "Protocol": rangefinder[1]},
        }
    schema = VehicleComponentsJsonSchema(VehicleComponents().load_schema())
    model = ComponentDataModel({"Components": components, "Format version": 1}, schema.get_all_value_datatypes(), schema)
    model.init_possible_choices(doc or {})
    return model


def connection(model: ComponentDataModel) -> tuple:
    return (model.get_component_value(TYPE_PATH), model.get_component_value(PROTOCOL_PATH))


def type_doc(**names: str) -> dict:
    """Parameter metadata for RNGFND1_TYPE; keyword names are n<value>."""
    return {"RNGFND1_TYPE": {"values": {key[1:]: value for key, value in names.items()}}}


@pytest.mark.parametrize(
    ("port", "offered", "not_offered"),
    [
        ("SERIAL4", "LightWareSerial", "DroneCAN"),
        ("I2C1", "LightWareI2C", "LightWareSerial"),
        ("CAN1", "DroneCAN", "LightWareI2C"),
        ("Analog", "Analog", "PWM"),
        ("PWM", "PWM", "Analog"),
        ("other", "MAVLink", "NMEA"),
    ],
)
def test_user_sees_only_the_sensors_that_fit_the_chosen_connection(port: str, offered: str, not_offered: str) -> None:
    """
    The protocol list follows the connection type.

    GIVEN: A Plane project with a Rangefinder
    WHEN: The user picks a connection type
    THEN: Only sensors that use that kind of connection are offered
    """
    model = component_model((port, offered))
    model.validate_all_data({TYPE_PATH: port})

    choices = model.get_combobox_values_for_path(PROTOCOL_PATH)

    assert offered in choices
    assert not_offered not in choices
    assert len(choices) == len(set(choices))


def test_user_can_choose_every_kind_of_connection() -> None:
    """
    All connection types a rangefinder can use are offered.

    GIVEN: A Plane project with a Rangefinder
    WHEN: The user opens the connection type list
    THEN: Serial, I2C, CAN, analog, PWM, other and None are available
    """
    choices = component_model(("None", "None")).get_combobox_values_for_path(TYPE_PATH)

    assert {"None", "Analog", "PWM", "other", *SERIAL_PORTS, *I2C_PORTS, *CAN_PORTS} <= set(choices)


def test_sensor_names_follow_the_firmware_parameter_metadata() -> None:
    """
    ArduPilot renamed some sensors between releases.

    GIVEN: Parameter metadata of a firmware that calls type 20 Benewake-Serial and does not know type 45
    WHEN: The user picks a serial connection
    THEN: The firmware's name is offered and unknown types are not
    """
    model = component_model(("SERIAL4", "Benewake-Serial"), type_doc(n0="None", n20="Benewake-Serial"))

    assert model.get_combobox_values_for_path(PROTOCOL_PATH) == ("Benewake-Serial",)


def test_unrecognized_firmware_sensors_do_not_enable_unavailable_protocols() -> None:
    """GIVEN only an unknown firmware type, WHEN selecting a serial port, THEN no unsupported sensor is offered."""
    model = component_model(("SERIAL4", "None"), type_doc(n90="FutureSensor"))

    assert model.get_combobox_values_for_path(PROTOCOL_PATH) == ("None",)


def test_saved_rangefinder_matches_the_vehicle_components_schema() -> None:
    """
    A project with a Rangefinder can be saved.

    GIVEN: Vehicle components that include a Rangefinder
    WHEN: They are checked against the schema used when saving
    THEN: Validation succeeds
    """
    schema = VehicleComponents().load_schema()
    component = {"Product": {"Manufacturer": "", "Model": ""}, "FC Connection": {"Type": "SERIAL4", "Protocol": "NMEA"}}

    components_schema = schema["properties"]["Components"]

    validate(component, {**components_schema["properties"]["Rangefinder"], "definitions": schema["definitions"]})

    assert "Rangefinder" not in components_schema["required"]


@pytest.mark.parametrize("port", ["Analog", "PWM", "other"])
def test_rangefinder_on_a_shared_connection_is_not_a_duplicate(port: str) -> None:
    """
    A battery monitor and a rangefinder can both be analog.

    GIVEN: A battery monitor and a rangefinder with the same non-exclusive connection type
    WHEN: The user saves the component editor
    THEN: No duplicate connection error is raised
    """
    model = component_model((port, port if port != "other" else "MAVLink"))
    battery_path = ("Battery Monitor", "FC Connection", "Type")

    _valid, errors = model.validate_all_data({battery_path: "Analog", TYPE_PATH: port})

    assert not [error for error in errors if "Duplicate" in error]


def test_rangefinder_cannot_take_the_gnss_serial_port() -> None:
    """
    Serial ports are exclusive.

    GIVEN: A GNSS receiver on SERIAL3
    WHEN: The user also puts the rangefinder on SERIAL3
    THEN: A duplicate connection error names the problem
    """
    model = component_model(("SERIAL3", "LightWareSerial"))
    gnss_path = ("GNSS Receiver", "FC Connection", "Type")

    valid, errors = model.validate_all_data({gnss_path: "SERIAL3", TYPE_PATH: "SERIAL3"})

    assert not valid
    assert any("Duplicate FC connection type 'SERIAL3'" in error for error in errors)


@pytest.mark.parametrize(
    ("fc_parameters", "expected"),
    [
        ({"RNGFND1_TYPE": 8, "SERIAL4_PROTOCOL": 9}, ("SERIAL4", "LightWareSerial")),
        ({"RNGFND1_TYPE": 8, "SERIAL2_PROTOCOL": 9, "SERIAL4_PROTOCOL": 9}, ("SERIAL2", "LightWareSerial")),
        ({"RNGFND1_TYPE": 24, "CAN_P2_DRIVER": 1}, ("CAN2", "DroneCAN")),
        ({"RNGFND1_TYPE": 24, **TWO_CAN_DRIVERS}, ("CAN1", "DroneCAN")),
        ({"RNGFND1_TYPE": 34, **TWO_CAN_DRIVERS}, ("CAN2", "Benewake_CAN")),
        ({"RNGFND1_TYPE": 33, **TWO_CAN_DRIVERS}, ("CAN1", "USD1_CAN")),
        ({"RNGFND1_TYPE": 33, **TWO_CAN_DRIVERS, "CAN_D2_PROTOCOL2": 7}, ("CAN2", "USD1_CAN")),
        ({"RNGFND1_TYPE": 24}, ("CAN1", "DroneCAN")),
        ({"RNGFND1_TYPE": 7}, ("I2C1", "LightWareI2C")),
        ({"RNGFND1_TYPE": 1}, ("Analog", "Analog")),
        ({"RNGFND1_TYPE": 22}, ("PWM", "PWM")),
        ({"RNGFND1_TYPE": 10}, ("other", "MAVLink")),
    ],
)
def test_flight_controller_rangefinder_is_imported(fc_parameters: dict[str, float], expected: tuple[str, str]) -> None:
    """
    The component is filled from the flight controller.

    GIVEN: A flight controller with a configured first rangefinder
    WHEN: Its parameters are imported into a project without a Rangefinder component
    THEN: The component is created with the matching connection and sensor
    """
    model = component_model()

    model.process_fc_parameters(fc_parameters, {})

    assert connection(model) == expected


def test_project_saved_before_the_component_existed_gets_a_none_rangefinder() -> None:
    """
    Every project has a Rangefinder entry, set to None until a sensor is configured.

    GIVEN: A project saved without a Rangefinder component
    WHEN: The user opens it
    THEN: The component exists with connection and sensor None, and validation reports nothing about it
    """
    model = component_model()

    model.post_init({})

    assert connection(model) == ("None", "None")
    _valid, errors = model.validate_all_data({})
    assert not [error for error in errors if "Rangefinder" in error or "Duplicate" in error]


def test_default_none_rangefinder_keeps_a_saved_sensor() -> None:
    """
    Opening a project does not replace a rangefinder the user already configured.

    GIVEN: A project with a configured Rangefinder
    WHEN: The user opens it
    THEN: The saved connection and sensor are unchanged
    """
    model = component_model(("SERIAL4", "LightWareSerial"))

    model.post_init({})

    assert connection(model) == ("SERIAL4", "LightWareSerial")


@pytest.mark.parametrize(
    ("fc_parameters", "expected"),
    [
        ({"RNGFND1_TYPE": 8, "SERIAL4_PROTOCOL": 9}, ("SERIAL4", "LightWareSerial")),
        ({"RNGFND1_TYPE": 24}, ("CAN1", "DroneCAN")),
        ({"RNGFND1_TYPE": 7}, ("I2C1", "LightWareI2C")),
        ({"RNGFND1_TYPE": 0}, ("None", "None")),
        ({"RNGFND1_TYPE": 8}, ("None", "None")),
        ({}, ("None", "None")),
    ],
)
def test_flight_controller_rangefinder_replaces_the_default_none(
    fc_parameters: dict[str, float], expected: tuple[str, str]
) -> None:
    """
    The None entry that every project has gives way to a real sensor.

    GIVEN: A project whose Rangefinder is still the default None
    WHEN: The flight controller parameters are imported
    THEN: A usable rangefinder replaces it, and anything else leaves None
    """
    model = component_model(("None", "None"))

    model.process_fc_parameters(fc_parameters, {})

    assert connection(model) == expected


def test_import_keeps_the_i2c_bus_the_user_chose() -> None:
    """
    RNGFND1_TYPE does not say which I2C bus is used.

    GIVEN: A Rangefinder the user placed on I2C3
    WHEN: Parameters with an I2C rangefinder are imported
    THEN: The bus stays I2C3
    """
    model = component_model(("I2C3", "LightWareI2C"))

    model.process_fc_parameters({"RNGFND1_TYPE": 7}, {})

    assert connection(model) == ("I2C3", "LightWareI2C")


@pytest.mark.parametrize("fc_parameters", [{"RNGFND1_TYPE": 0}, {"RNGFND1_TYPE": 8}, {"RNGFND1_TYPE": 999}, {}])
def test_no_component_is_created_without_a_usable_rangefinder(fc_parameters: dict[str, float]) -> None:
    """
    Projects only gain a component when there is something to describe.

    GIVEN: A project without a Rangefinder component
    WHEN: Parameters without a usable rangefinder are imported (disabled, serial without a port, unknown, absent)
    THEN: No Rangefinder component is added
    """
    model = component_model()

    model.process_fc_parameters(fc_parameters, {})

    assert "Rangefinder" not in model.get_all_components()


@pytest.mark.parametrize("invalid_type", [8.9, float("inf"), float("nan")])
def test_invalid_rangefinder_type_preserves_existing_sensor(invalid_type: float) -> None:
    """GIVEN an existing I2C sensor, WHEN the imported type is invalid, THEN the existing sensor is preserved."""
    model = component_model(("I2C3", "LightWareI2C"))

    model.process_fc_parameters({"RNGFND1_TYPE": invalid_type, "SERIAL4_PROTOCOL": 9}, {})

    assert connection(model) == ("I2C3", "LightWareI2C")


@pytest.mark.parametrize("invalid_driver", [1.5, float("inf"), float("nan")])
def test_invalid_can_driver_does_not_hide_a_working_rangefinder_bus(invalid_driver: float) -> None:
    """GIVEN an invalid CAN1 driver, WHEN importing a DroneCAN rangefinder, THEN the valid CAN2 driver is used."""
    model = component_model()

    model.process_fc_parameters(
        {"RNGFND1_TYPE": 24, "CAN_P1_DRIVER": invalid_driver, "CAN_P2_DRIVER": 1, "CAN_D1_PROTOCOL": 1}, {}
    )

    assert connection(model) == ("CAN2", "DroneCAN")


def test_disabled_rangefinder_resets_an_existing_component() -> None:
    """
    An existing component reflects a disabled sensor.

    GIVEN: A project with a configured Rangefinder
    WHEN: The flight controller reports RNGFND1_TYPE 0
    THEN: The connection and sensor become None
    """
    model = component_model(("SERIAL4", "LightWareSerial"))

    model.process_fc_parameters({"RNGFND1_TYPE": 0}, {})

    assert connection(model) == ("None", "None")


def test_import_uses_the_sensor_name_of_the_firmware() -> None:
    """
    The stored name must match the metadata used to compute RNGFND1_TYPE later.

    GIVEN: Metadata that calls type 20 Benewake-Serial
    WHEN: A flight controller with type 20 is imported
    THEN: The component stores that name
    """
    model = component_model()

    model.process_fc_parameters({"RNGFND1_TYPE": 20, "SERIAL5_PROTOCOL": 9}, type_doc(n20="Benewake-Serial"))

    assert connection(model) == ("SERIAL5", "Benewake-Serial")


def test_import_checks_the_sensor_table_against_the_metadata() -> None:
    """
    A table that falls behind ArduPilot is reported.

    GIVEN: Parameter metadata with a sensor type the component editor does not know
    WHEN: Flight controller parameters are imported
    THEN: The rangefinder table is checked against it
    """
    model = component_model()
    doc = type_doc(n0="None", n99="FutureSensor")

    with patch.object(model, "_verify_dict_is_uptodate") as verify:
        model.process_fc_parameters({}, doc)

    assert (doc, RANGEFINDER_CONNECTION, "RNGFND1_TYPE", "values") in [call.args for call in verify.call_args_list]


def metadata_of_firmware(**renamed: str) -> dict[str, dict[str, dict[str, str]]]:
    """RNGFND1_TYPE metadata listing every sensor of the table, with some names replaced (keyword n<value>)."""
    names = {code: str(entry["protocol"]) for code, entry in RANGEFINDER_CONNECTION.items()}
    names.update({key[1:]: value for key, value in renamed.items()})
    return {"RNGFND1_TYPE": {"values": names}}


@pytest.mark.parametrize(
    "doc",
    [
        pytest.param(metadata_of_firmware(n100="SITL"), id="current names"),
        pytest.param(
            metadata_of_firmware(n20="Benewake-Serial", n25="BenewakeTFminiPlus-I2C", n100="SITL"),
            id="names before ArduPilot 4.7",
        ),
        pytest.param(
            metadata_of_firmware(n46="BenewakeTFS20L-I2C", n47="DTS6012M-Serial", n100="SITL"),
            id="names after ArduPilot 4.7",
        ),
    ],
)
def test_import_does_not_warn_about_known_sensors(
    doc: dict[str, dict[str, dict[str, str]]], caplog: pytest.LogCaptureFixture
) -> None:
    """
    A table that matches the firmware stays quiet.

    GIVEN: Parameter metadata of ArduPilot 4.5/4.6, 4.7 or master, which differ in some sensor names and all list SITL
    WHEN: The rangefinder table is checked against the metadata during a flight controller import
    THEN: The table is accepted and no warning or error is logged
    """
    model = component_model()
    caplog.clear()  # loading the schema may log at DEBUG level when the root logger allows it

    with caplog.at_level("WARNING"):
        is_valid = model._verify_dict_is_uptodate(doc, RANGEFINDER_CONNECTION, "RNGFND1_TYPE", "values")  # pylint: disable=protected-access

    assert is_valid
    assert [record.getMessage() for record in caplog.records if record.levelno >= logging.WARNING] == []


def test_simulated_rangefinder_is_imported_without_a_physical_connection() -> None:
    """
    The simulator's rangefinder is a known sensor.

    GIVEN: Metadata that lists the SITL rangefinder, as every ArduPilot release does
    WHEN: A flight controller with RNGFND1_TYPE set to it is imported
    THEN: The component shows the SITL sensor on the connection that needs no pin or port
    """
    model = component_model()

    model.process_fc_parameters({"RNGFND1_TYPE": 100}, type_doc(n100="SITL"))

    assert connection(model) == ("other", "SITL")


@pytest.mark.parametrize(
    ("saved", "doc", "expected"),
    [
        pytest.param(
            ("I2C1", "BenewakeTFS20L"),
            metadata_of_firmware(n46="BenewakeTFS20L-I2C", n47="DTS6012M-Serial"),
            ("I2C1", "BenewakeTFS20L-I2C"),
            id="4.7 name opened with master",
        ),
        pytest.param(
            ("SERIAL4", "DTS6012M"),
            metadata_of_firmware(n46="BenewakeTFS20L-I2C", n47="DTS6012M-Serial"),
            ("SERIAL4", "DTS6012M-Serial"),
            id="4.7 serial name opened with master",
        ),
        pytest.param(
            ("SERIAL4", "DTS6012M-Serial"),
            metadata_of_firmware(),
            ("SERIAL4", "DTS6012M"),
            id="master name opened with 4.7",
        ),
        pytest.param(
            ("SERIAL4", "Benewake-Serial"),
            metadata_of_firmware(),
            ("SERIAL4", "BenewakeTFmini-Serial"),
            id="4.6 name opened with 4.7",
        ),
        pytest.param(
            ("SERIAL4", "DTS6012M"),
            metadata_of_firmware(),
            ("SERIAL4", "DTS6012M"),
            id="name already matches",
        ),
        pytest.param(("SERIAL4", "DTS6012M"), {}, ("SERIAL4", "DTS6012M"), id="no metadata"),
    ],
)
def test_saved_sensor_name_follows_the_loaded_firmware(
    saved: tuple[str, str], doc: dict[str, dict[str, dict[str, str]]], expected: tuple[str, str]
) -> None:
    """
    A sensor saved under another firmware version's name gets the loaded firmware's name.

    GIVEN: A project whose Rangefinder sensor was saved with the name another ArduPilot version uses
    WHEN: The project is loaded with the parameter metadata of the current firmware
    THEN: The sensor uses the current firmware's name for the same RNGFND1_TYPE, so step 62 derives the right type
    """
    model = component_model(saved, doc)

    model.correct_display_values_in_loaded_data()

    assert connection(model) == expected


@pytest.mark.parametrize(
    ("saved", "expected"),
    [
        pytest.param("DTS6012M", "DTS6012M-Serial", id="4.7 name is renamed"),
        pytest.param("DTS6012M-Serial", "DTS6012M-Serial", id="current name is kept"),
    ],
)
def test_project_sensor_name_follows_the_firmware_without_the_component_editor(
    tmp_path: Path, saved: str, expected: str
) -> None:
    """
    Configuration steps see the loaded firmware's sensor name even if the component editor is never opened.

    GIVEN: A project whose Rangefinder sensor was saved with the ArduPilot 4.7 name
    WHEN: The parameter metadata of a firmware that renamed the sensor is loaded
    THEN: The project's component data, which step 62 derives RNGFND1_TYPE from, uses the new name
    AND: The rename alone does not count as an unsaved component edit
    """
    filesystem = LocalFilesystem("", "ArduPlane", "4.8.0", False, False)  # noqa: FBT003
    saved_data = {"Components": {"Rangefinder": {"FC Connection": {"Type": "SERIAL4", "Protocol": saved}}}}
    (tmp_path / filesystem.vehicle_components_fs.json_filename).write_text(json.dumps(saved_data), encoding="utf-8")
    filesystem.vehicle_components_fs.load_json_data(str(tmp_path))
    names = metadata_of_firmware(n46="BenewakeTFS20L-I2C", n47="DTS6012M-Serial")["RNGFND1_TYPE"]["values"]
    metadata = {"RNGFND1_TYPE": {"humanName": "Rangefinder type", "documentation": [], "fields": {}, "values": names}}
    with (
        patch("ardupilot_methodic_configurator.backend_filesystem.download_file_from_url", return_value=True),
        patch("ardupilot_methodic_configurator.backend_filesystem.parse_parameter_metadata", return_value=metadata),
    ):
        filesystem.load_parameter_metadata_for_flight_controller("ArduPlane", "4.8.0")

    rangefinder = filesystem.get_eval_variables()["vehicle_components"]["Rangefinder"]
    assert rangefinder["FC Connection"]["Protocol"] == expected
    assert not filesystem.vehicle_components_fs.has_unsaved_changes(), "a rename alone must not ask to save"


def test_project_without_rangefinder_metadata_keeps_the_saved_name() -> None:
    """
    Without RNGFND1_TYPE metadata the saved sensor name is left alone.

    GIVEN: A project with a Rangefinder saved under the ArduPilot 4.7 name
    WHEN: Parameter metadata without RNGFND1_TYPE is loaded
    THEN: The saved name is unchanged
    """
    filesystem = LocalFilesystem("", "ArduPlane", "4.8.0", False, False)  # noqa: FBT003
    filesystem.vehicle_components_fs.data = {
        "Components": {"Rangefinder": {"FC Connection": {"Type": "SERIAL4", "Protocol": "DTS6012M"}}}
    }
    metadata = {"ROLL_P": {"humanName": "Roll P", "documentation": [], "fields": {}, "values": {}}}
    with (
        patch("ardupilot_methodic_configurator.backend_filesystem.download_file_from_url", return_value=True),
        patch("ardupilot_methodic_configurator.backend_filesystem.parse_parameter_metadata", return_value=metadata),
    ):
        filesystem.load_parameter_metadata_for_flight_controller("ArduPlane", "4.8.0")

    assert filesystem.vehicle_components_fs.data["Components"]["Rangefinder"]["FC Connection"]["Protocol"] == "DTS6012M"


def test_reloaded_project_keeps_the_firmware_sensor_name(tmp_path: Path) -> None:
    """
    Reloading the project's component file keeps the loaded firmware's sensor name.

    GIVEN: Parameter metadata of a firmware that renamed the sensor is already loaded
    WHEN: vehicle_components.json, saved with the ArduPilot 4.7 name, is read again, as the component editor does
    THEN: The reloaded data uses the new name, so step 62 derives the right RNGFND1_TYPE
    AND: The rename alone does not count as an unsaved component edit
    """
    filesystem = LocalFilesystem("", "ArduPlane", "4.8.0", False, False)  # noqa: FBT003
    names = metadata_of_firmware(n46="BenewakeTFS20L-I2C", n47="DTS6012M-Serial")["RNGFND1_TYPE"]["values"]
    metadata = {"RNGFND1_TYPE": {"humanName": "Rangefinder type", "documentation": [], "fields": {}, "values": names}}
    with (
        patch("ardupilot_methodic_configurator.backend_filesystem.download_file_from_url", return_value=True),
        patch("ardupilot_methodic_configurator.backend_filesystem.parse_parameter_metadata", return_value=metadata),
    ):
        filesystem.load_parameter_metadata_for_flight_controller("ArduPlane", "4.8.0")
    saved_data = {"Components": {"Rangefinder": {"FC Connection": {"Type": "SERIAL4", "Protocol": "DTS6012M"}}}}
    (tmp_path / filesystem.vehicle_components_fs.json_filename).write_text(json.dumps(saved_data), encoding="utf-8")

    reloaded = filesystem.load_vehicle_components_json_data(str(tmp_path))

    assert reloaded["Components"]["Rangefinder"]["FC Connection"]["Protocol"] == "DTS6012M-Serial"
    rangefinder = filesystem.get_eval_variables()["vehicle_components"]["Rangefinder"]
    assert rangefinder["FC Connection"]["Protocol"] == "DTS6012M-Serial"
    assert not filesystem.vehicle_components_fs.has_unsaved_changes(), "a rename alone must not ask to save"


def test_every_can_sensor_has_a_can_protocol() -> None:
    """
    The import knows the CAN protocol of every CAN sensor.

    GIVEN: The table of rangefinder types
    WHEN: The types on a CAN bus are collected
    THEN: They are exactly the ones with a CAN protocol
    """
    can_types = {code for code, entry in RANGEFINDER_CONNECTION.items() if entry["type"] == CAN_PORTS}

    assert can_types == set(RANGEFINDER_CAN_PROTOCOLS)


def test_old_project_gets_an_unset_rangefinder_without_an_unsaved_edit(tmp_path: Path) -> None:
    """
    Opening a project saved before the component existed does not ask to save it.

    GIVEN: A vehicle_components.json without a Rangefinder
    WHEN: It is loaded
    THEN: The project has a Rangefinder set to None, and this is not an unsaved component edit
    """
    filesystem = LocalFilesystem("", "ArduPlane", "4.7.0", False, False)  # noqa: FBT003
    saved_data = {"Components": {"Frame": {"Specifications": {"TOW min Kg": 1}}}}
    (tmp_path / filesystem.vehicle_components_fs.json_filename).write_text(json.dumps(saved_data), encoding="utf-8")

    loaded = filesystem.load_vehicle_components_json_data(str(tmp_path))

    assert loaded["Components"]["Rangefinder"]["FC Connection"] == {"Type": "None", "Protocol": "None"}
    assert not filesystem.vehicle_components_fs.has_unsaved_changes()


def test_project_without_component_data_stays_empty(tmp_path: Path) -> None:
    """
    A missing component file is still reported as missing.

    GIVEN: A directory without vehicle_components.json
    WHEN: The component data is loaded
    THEN: No Rangefinder is invented
    """
    filesystem = LocalFilesystem("", "ArduPlane", "4.7.0", False, False)  # noqa: FBT003

    assert filesystem.load_vehicle_components_json_data(str(tmp_path)) == {}
