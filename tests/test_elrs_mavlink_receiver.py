#!/usr/bin/env python3
"""
Check the ExpressLRS MAVLink receiver option of the RC Receiver component.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2026 ArduPilot Methodic Configurator contributors

SPDX-License-Identifier: GPL-3.0-or-later
"""

import json
from copy import deepcopy
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest
from test_data_model_vehicle_components_common import ComponentDataModelFixtures

from ardupilot_methodic_configurator.data_model_configuration_step import ConfigurationStepProcessor
from ardupilot_methodic_configurator.data_model_par_dict import Par, ParDict
from ardupilot_methodic_configurator.data_model_safe_evaluator import safe_evaluate
from ardupilot_methodic_configurator.data_model_vehicle_components_import import ComponentDataModelImport
from ardupilot_methodic_configurator.data_model_vehicle_components_templates import ComponentDataModelTemplates
from ardupilot_methodic_configurator.data_model_vehicle_components_validation import ComponentDataModelValidation
from ardupilot_methodic_configurator.data_model_vehicle_project import VehicleProjectManager
from ardupilot_methodic_configurator.frontend_tkinter_component_editor_base import ComponentEditorWindowBase
from ardupilot_methodic_configurator.frontend_tkinter_component_template_manager import ComponentTemplateManager

PACKAGE_DIR = Path(__file__).resolve().parent.parent / "ardupilot_methodic_configurator"
RECEIVER_STEPS = {
    "ArduPlane": "05_remote_controller_receiver.param",
    "ArduCopter": "05_remote_controller_receiver.param",
    "Heli": "08_remote_controller_receiver.param",
    "Rover": "08_remote_controller_receiver.param",
}


def derived_parameters(
    vehicle_type: str, connection: str, protocol: str, sysid: int | None = None, firmware: str | None = "4.7.3"
) -> dict[str, float | str]:
    """Evaluate the derived parameters of the receiver step the way the application does, without a flight controller."""
    steps = json.loads((PACKAGE_DIR / f"configuration_steps_{vehicle_type}.json").read_text(encoding="utf-8"))["steps"]
    flight_controller: dict = {"Firmware": {}, "Specifications": {}}
    if firmware is not None:
        flight_controller["Firmware"]["Version"] = f"{firmware} official" if firmware.strip() else firmware
    if sysid is not None:
        flight_controller["Specifications"]["MAVLink System ID"] = sysid
    variables = {
        "vehicle_components": {
            "RC Receiver": {"FC Connection": {"Type": connection, "Protocol": protocol}},
            "Flight Controller": flight_controller,
        },
        "fc_parameters": {},
    }
    result: dict[str, float | str] = {}
    for name, info in steps[RECEIVER_STEPS[vehicle_type]]["derived_parameters"].items():
        if "if" in info and not safe_evaluate(info["if"], variables):
            continue
        if "New Value" in info:
            result[name] = safe_evaluate(str(info["New Value"]), variables)
    return result


@pytest.mark.parametrize("vehicle_type", RECEIVER_STEPS)
def test_elrs_mavlink_receiver_configures_the_serial_port(vehicle_type: str) -> None:
    """
    ELRS MAVLink receiver on a serial port sets MAVLink2, 460800 baud, RSSI and the system ID.

    GIVEN: An RC Receiver on SERIAL2 with the MAVLink2 protocol and MAV_SYSID 7
    WHEN: The derived parameters of the receiver step are computed
    THEN: SERIAL2 uses MAVLink2 at 460 kbaud, RSSI_TYPE is 5, MAV_SYSID is 7 and RC_PROTOCOLS stays at All
    """
    derived = derived_parameters(vehicle_type, "SERIAL2", "MAVLink2", sysid=7)

    assert derived["SERIAL2_PROTOCOL"] == 2
    assert derived["SERIAL2_BAUD"] == 460
    assert derived["RSSI_TYPE"] == 5
    assert derived["MAV_SYSID"] == 7
    assert derived["RC_PROTOCOLS"] == "All"  # resolved to the default value 1 by the parameter metadata
    assert not {name for name in derived if name.startswith("SERIAL") and not name.startswith("SERIAL2")}


@pytest.mark.parametrize("vehicle_type", RECEIVER_STEPS)
def test_a_project_without_a_system_id_leaves_the_vehicle_id_alone(vehicle_type: str) -> None:
    """
    A system ID that nobody chose is not proposed to the flight controller.

    GIVEN: A project that never got a MAVLink system ID
    WHEN: The derived parameters are computed for an ELRS MAVLink receiver
    THEN: No system ID row is derived, so the flight controller keeps its own
    """
    assert not {"MAV_SYSID", "SYSID_THISMAV"} & set(derived_parameters(vehicle_type, "SERIAL3", "MAVLink2"))


@pytest.mark.parametrize("vehicle_type", RECEIVER_STEPS)
@pytest.mark.parametrize(("connection", "protocol"), [("SERIAL2", "CRSF"), ("SERIAL2", "MAVRadio"), ("RCin/SBUS", "SBUS")])
def test_other_receivers_are_unchanged(vehicle_type: str, connection: str, protocol: str) -> None:
    """
    Receivers other than ELRS MAVLink keep their derived parameters.

    GIVEN: A receiver that is not an ELRS MAVLink receiver
    WHEN: The derived parameters are computed
    THEN: Serial ports still get RCIN, and no baud rate, RSSI or system ID is derived
    """
    derived = derived_parameters(vehicle_type, connection, protocol)

    assert derived["RC_PROTOCOLS"] == protocol
    assert derived.get("SERIAL2_PROTOCOL") == (23 if connection == "SERIAL2" else None)
    assert not {"RSSI_TYPE", "MAV_SYSID", "SERIAL2_BAUD"} & set(derived)


def test_mavlink2_is_offered_for_serial_ports_only() -> None:
    """
    MAVLink2 is a serial-only receiver protocol.

    GIVEN: The component data model
    WHEN: The RC Receiver protocol choices are updated for a connection type
    THEN: MAVLink2 is offered on serial ports, but not on RCin/SBUS or CAN
    """
    model = ComponentDataModelFixtures.create_empty_model(ComponentDataModelValidation)
    path = ("RC Receiver", "FC Connection", "Protocol")

    model._update_rc_receiver_protocol_choices("SERIAL4", path)  # pylint: disable=protected-access
    assert "MAVLink2" in model._possible_choices[path]  # pylint: disable=protected-access
    assert "MAVRadio" in model._possible_choices[path]  # pylint: disable=protected-access

    model._update_rc_receiver_protocol_choices("RCin/SBUS", path)  # pylint: disable=protected-access
    assert "MAVLink2" not in model._possible_choices[path]  # pylint: disable=protected-access


def test_mavlink_system_id_is_validated() -> None:
    """
    The MAVLink System ID has a validation rule.

    GIVEN: The Flight Controller MAVLink System ID rule
    WHEN: It is listed among the validation rules
    THEN: It is an integer between 1 and 255
    """
    rule = ComponentDataModelValidation.VALIDATION_RULES[("Flight Controller", "Specifications", "MAVLink System ID")]
    assert rule[0] is int
    assert rule[1] == (1, 255)


def test_moving_the_receiver_port_never_overwrites_an_occupied_baud_row() -> None:
    """
    Moving an ELRS MAVLink receiver to another serial port keeps the safeguard against data loss.

    GIVEN: A step file with the receiver rows on SERIAL2 and an existing SERIAL3_BAUD row
    WHEN: The connection is moved from SERIAL2 to SERIAL3
    THEN: The protocol row moves, but the occupied SERIAL3_BAUD is reported as a conflict and not overwritten
    """
    parameters = ParDict(
        {
            "SERIAL2_PROTOCOL": Par(2, ""),
            "SERIAL2_BAUD": Par(460, ""),
            "SERIAL3_BAUD": Par(57, ""),
            "RSSI_TYPE": Par(5, ""),
        }
    )

    plan = ConfigurationStepProcessor.plan_file_connection_renames(parameters, "SERIAL3", serial_source="SERIAL2")

    assert ("SERIAL2_PROTOCOL", "SERIAL3_PROTOCOL") in plan.renames
    assert ("SERIAL2_BAUD", "SERIAL3_BAUD") in plan.conflicts
    assert all(old != "RSSI_TYPE" for old, _new in plan.renames + plan.conflicts)


def reopen_with_flight_controller(serial_protocol: int, receiver_protocol: str = "MAVLink2") -> ComponentDataModelImport:
    """Import the parameters of a connected flight controller into a project that has an ELRS receiver on SERIAL2."""
    model = ComponentDataModelFixtures.create_realistic_model(ComponentDataModelImport)
    model.set_component_value(("RC Receiver", "FC Connection", "Type"), "SERIAL2")
    model.set_component_value(("RC Receiver", "FC Connection", "Protocol"), receiver_protocol)
    model.set_component_value(("Telemetry", "FC Connection", "Type"), "SERIAL1")
    model.set_component_value(("Telemetry", "FC Connection", "Protocol"), "MAVLink2")
    model.process_fc_parameters({"RC_PROTOCOLS": 1, "SERIAL2_PROTOCOL": serial_protocol, "SERIAL2_BAUD": 460}, {})
    return model


def test_reopening_the_project_keeps_the_elrs_mavlink_receiver() -> None:
    """
    The flight controller import does not turn an ELRS MAVLink receiver back into an RCIN receiver.

    GIVEN: A project with the MAVLink2 receiver on SERIAL2, and a flight controller that was configured by this software
    WHEN: The project is reopened and the flight controller parameters are imported
    THEN: The receiver keeps its MAVLink2 protocol, and the port is not assigned to the telemetry component
    """
    model = reopen_with_flight_controller(serial_protocol=2)

    assert model.get_component_value(("RC Receiver", "FC Connection", "Type")) == "SERIAL2"
    assert model.get_component_value(("RC Receiver", "FC Connection", "Protocol")) == "MAVLink2"
    assert model.get_component_value(("Telemetry", "FC Connection", "Type")) == "SERIAL1"


def test_reopening_the_project_still_imports_rc_protocols_for_other_receivers() -> None:
    """
    Receivers other than ELRS MAVLink still follow RC_PROTOCOLS of the flight controller.

    GIVEN: A project whose receiver is not ELRS MAVLink, and a flight controller with RC_PROTOCOLS 1
    WHEN: The flight controller parameters are imported
    THEN: The receiver protocol follows the flight controller as before
    """
    model = reopen_with_flight_controller(serial_protocol=23, receiver_protocol="CRSF")

    assert model.get_component_value(("RC Receiver", "FC Connection", "Protocol")) == "All"


def test_reopening_follows_a_flight_controller_that_no_longer_uses_mavlink2() -> None:
    """
    The saved MAVLink2 receiver only wins while the flight controller still has MAVLink2 on that port.

    GIVEN: A project with the MAVLink2 receiver on SERIAL2, and a flight controller whose SERIAL2 is now RCIN
    WHEN: The flight controller parameters are imported
    THEN: The receiver protocol follows the flight controller's RC_PROTOCOLS
    """
    model = reopen_with_flight_controller(serial_protocol=23)

    assert model.get_component_value(("RC Receiver", "FC Connection", "Protocol")) == "All"


@pytest.mark.parametrize("vehicle_type", RECEIVER_STEPS)
@pytest.mark.parametrize(
    ("firmware", "name", "absent"),
    [
        ("4.5.7", "SYSID_THISMAV", "MAV_SYSID"),
        ("4.6.3", "SYSID_THISMAV", "MAV_SYSID"),
        ("4.7.0", "MAV_SYSID", "SYSID_THISMAV"),
    ],
)
def test_system_id_parameter_name_follows_the_firmware_version(
    vehicle_type: str, firmware: str, name: str, absent: str
) -> None:
    """
    The system ID is written to the parameter that the firmware has.

    GIVEN: An ELRS MAVLink receiver and a firmware older or newer than 4.7
    WHEN: The derived parameters are computed
    THEN: The system ID uses SYSID_THISMAV before 4.7 and MAV_SYSID from 4.7 on
    """
    derived = derived_parameters(vehicle_type, "SERIAL2", "MAVLink2", sysid=7, firmware=firmware)

    assert derived[name] == 7
    assert absent not in derived


@pytest.mark.parametrize("vehicle_type", RECEIVER_STEPS)
def test_stale_mavlink2_protocol_on_a_non_serial_connection_derives_nothing(vehicle_type: str) -> None:
    """
    A MAVLink2 protocol left over after leaving the serial port has no effect.

    GIVEN: A receiver switched to RCin/SBUS while the saved protocol is still MAVLink2
    WHEN: The derived parameters are computed
    THEN: No RSSI type or system ID is derived
    """
    derived = derived_parameters(vehicle_type, "RCin/SBUS", "MAVLink2", sysid=7)

    assert not {"RSSI_TYPE", "MAV_SYSID", "SYSID_THISMAV"} & set(derived)


@pytest.mark.parametrize("other_port", ["SERIAL1", "SERIAL7"])
def test_another_rcin_port_does_not_take_over_the_elrs_mavlink_receiver(other_port: str) -> None:
    """
    A second UART set to RCIN does not move the receiver, whatever its number.

    GIVEN: The MAVLink2 receiver on SERIAL2, and a flight controller with another port set to RCIN
    WHEN: The flight controller parameters are imported
    THEN: The receiver stays on SERIAL2 with MAVLink2, and SERIAL2 is not assigned to telemetry
    """
    model = ComponentDataModelFixtures.create_realistic_model(ComponentDataModelImport)
    model.set_component_value(("RC Receiver", "FC Connection", "Type"), "SERIAL2")
    model.set_component_value(("RC Receiver", "FC Connection", "Protocol"), "MAVLink2")
    model.set_component_value(("Telemetry", "FC Connection", "Type"), "None")

    model.process_fc_parameters({"RC_PROTOCOLS": 1, "SERIAL2_PROTOCOL": 2, f"{other_port}_PROTOCOL": 23}, {})

    assert model.get_component_value(("RC Receiver", "FC Connection", "Type")) == "SERIAL2"
    assert model.get_component_value(("RC Receiver", "FC Connection", "Protocol")) == "MAVLink2"
    assert model.get_component_value(("Telemetry", "FC Connection", "Type")) == "None"


@pytest.mark.parametrize(
    ("baud", "rcin_port", "expected"),
    [
        (57, "SERIAL1", ("SERIAL1", "All", "SERIAL2")),  # SERIAL2 is a telemetry port, the receiver is on SERIAL1
        (57, "SERIAL7", ("SERIAL7", "All", "SERIAL2")),
        (57, None, ("SERIAL2", "MAVLink2", "None")),  # no other receiver port, so the choice is kept
        (460, "SERIAL7", ("SERIAL2", "MAVLink2", "None")),
        (460800, "SERIAL7", ("SERIAL2", "MAVLink2", "None")),
    ],
)
def test_receiver_from_a_template_moves_to_the_rcin_port_if_its_own_port_has_another_baud_rate(
    baud: int, rcin_port: str | None, expected: tuple[str, str, str]
) -> None:
    """
    A MAVLink2 receiver of a custom template does not claim a telemetry port of the flight controller.

    GIVEN: A new project from a template with the MAVLink2 receiver on SERIAL2
    WHEN: The components are inferred from a flight controller with MAVLink2 on SERIAL2
    THEN: The receiver moves only if SERIAL2 does not run at 460800 baud and another port is set to RCIN
    """
    model = ComponentDataModelFixtures.create_realistic_model(ComponentDataModelImport)
    model.set_component_value(("RC Receiver", "FC Connection", "Type"), "SERIAL2")
    model.set_component_value(("RC Receiver", "FC Connection", "Protocol"), "MAVLink2")
    model.set_component_value(("Telemetry", "FC Connection", "Type"), "None")
    fc_parameters = {"RC_PROTOCOLS": 1, "SERIAL2_PROTOCOL": 2, "SERIAL2_BAUD": baud}
    if rcin_port:
        fc_parameters[f"{rcin_port}_PROTOCOL"] = 23

    model.process_fc_parameters(fc_parameters, {})

    receiver = ("RC Receiver", "FC Connection")
    assert (
        model.get_component_value((*receiver, "Type")),
        model.get_component_value((*receiver, "Protocol")),
        model.get_component_value(("Telemetry", "FC Connection", "Type")),
    ) == expected


SYSTEM_ID = ("Flight Controller", "Specifications", "MAVLink System ID")


@pytest.mark.parametrize("name", ["MAV_SYSID", "SYSID_THISMAV"])
def test_import_takes_the_system_id_of_the_flight_controller(name: str) -> None:
    """
    A vehicle that already has its own system ID keeps it.

    GIVEN: A project with the default system ID, and a flight controller with system ID 7
    WHEN: The flight controller parameters are imported
    THEN: The project system ID is 7
    """
    model = ComponentDataModelFixtures.create_realistic_model(ComponentDataModelImport)

    model.process_fc_parameters({name: 7.0}, {})

    assert model.get_component_value(SYSTEM_ID) == 7


def test_import_keeps_a_system_id_chosen_in_the_component_editor() -> None:
    """
    A system ID the user chose is not replaced by the one still on the flight controller.

    GIVEN: A project with system ID 9, not yet written to a flight controller that has 1
    WHEN: The existing project is opened in the component editor, which offers it the ID of the controller
    THEN: The project system ID stays 9
    """
    model = ComponentDataModelFixtures.create_realistic_model(ComponentDataModelImport)
    model.set_component_value(SYSTEM_ID, 9)

    model.set_system_id_from_fc_parameters({"MAV_SYSID": 1})

    assert model.get_component_value(SYSTEM_ID) == 9


def test_inferring_a_new_project_from_a_template_takes_the_controller_system_id() -> None:
    """
    A new project from a template with its own system ID takes the ID of the controller when inferring.

    GIVEN: A new project from a template with system ID 7, opened in the component editor
    WHEN: "Infer component specifications from FC" applies the parameters of a controller with ID 3
    THEN: The project has ID 3
    """
    template = ComponentDataModelFixtures.create_realistic_model(ComponentDataModelImport)
    template.set_component_value(SYSTEM_ID, 7)
    editor = object.__new__(ComponentEditorWindowBase)
    editor.data_model = reopen_saved_project(template.get_component_data_to_save())
    editor.data_model.set_system_id_from_fc_parameters({"MAV_SYSID": 3})  # opening the editor alone keeps the ID
    assert editor.data_model.get_component_value(SYSTEM_ID) == 7

    editor.set_values_from_fc_parameters({"MAV_SYSID": 3}, {})

    assert editor.data_model.get_component_value(SYSTEM_ID) == 3


@pytest.mark.parametrize("vehicle_type", RECEIVER_STEPS)
def test_a_receiver_without_a_protocol_still_gets_its_serial_port_configured(vehicle_type: str) -> None:
    """
    A receiver that only has a connection Type is an RCIN receiver, as before the MAVLink2 option.

    GIVEN: An RC Receiver on SERIAL2 without a Protocol, which the schema does not require
    WHEN: The serial port rules of the receiver step are evaluated
    THEN: SERIAL2_PROTOCOL is RCIN with its reason, and no ELRS MAVLink row is derived
    """
    steps = json.loads((PACKAGE_DIR / f"configuration_steps_{vehicle_type}.json").read_text(encoding="utf-8"))["steps"]
    rules = steps[RECEIVER_STEPS[vehicle_type]]["derived_parameters"]
    variables = {
        "vehicle_components": {
            "RC Receiver": {"FC Connection": {"Type": "SERIAL2"}},
            "Flight Controller": {"Firmware": {"Version": "4.7.3"}, "Specifications": {"MAVLink System ID": 7}},
        }
    }

    assert safe_evaluate(rules["SERIAL2_PROTOCOL"]["if"], variables)
    assert safe_evaluate(rules["SERIAL2_PROTOCOL"]["New Value"], variables) == 23
    assert safe_evaluate(rules["SERIAL2_PROTOCOL"]["Change Reason"], variables) == "RC receiver on SERIAL2 requires RCIN"
    for name in ("SERIAL2_BAUD", "RSSI_TYPE", "MAV_SYSID", "SYSID_THISMAV"):
        assert not safe_evaluate(rules[name]["if"], variables)


def reopen_saved_project(saved_data: dict) -> ComponentDataModelImport:
    """Load the component data that an earlier session saved into a new data model."""
    model = ComponentDataModelImport(
        deepcopy(saved_data),
        ComponentDataModelFixtures.create_component_datatypes(),
        ComponentDataModelFixtures.create_schema(),
    )
    model.post_init({})
    return model


def saved_system_id(model: ComponentDataModelImport) -> int | None:
    """Return the system ID that would be written to vehicle_components.json."""
    return model.get_component_data_to_save()["Components"]["Flight Controller"]["Specifications"].get("MAVLink System ID")


def test_a_default_system_id_that_nobody_chose_is_not_saved() -> None:
    """
    Saving a project does not turn the default system ID into a choice.

    GIVEN: A project without a system ID, edited with no flight controller connected
    WHEN: The component data is saved
    THEN: No system ID is saved, so a flight controller connected later still provides it
    """
    model = ComponentDataModelFixtures.create_realistic_model(ComponentDataModelImport)

    assert model.get_component_value(SYSTEM_ID) == 1
    assert saved_system_id(model) is None

    reopened = reopen_saved_project(model.get_component_data_to_save())
    reopened.set_system_id_from_fc_parameters({"MAV_SYSID": 7})

    assert reopened.get_component_value(SYSTEM_ID) == 7


def test_choosing_system_id_one_sticks_on_a_vehicle_with_another_id() -> None:
    """
    The user can choose the default 1 for a vehicle that currently has 7.

    GIVEN: A project that took system ID 7 from the flight controller
    WHEN: The user changes it to 1, saves, and reopens the project with the flight controller still on 7
    THEN: The system ID stays 1
    """
    model = ComponentDataModelFixtures.create_realistic_model(ComponentDataModelImport)
    model.set_system_id_from_fc_parameters({"MAV_SYSID": 7})
    model.set_component_value(SYSTEM_ID, 1)

    assert saved_system_id(model) == 1

    reopened = reopen_saved_project(model.get_component_data_to_save())
    reopened.set_system_id_from_fc_parameters({"MAV_SYSID": 7})

    assert reopened.get_component_value(SYSTEM_ID) == 1


def test_a_system_id_typed_by_the_user_is_saved() -> None:
    """
    A system ID other than the default is a choice even without a flight controller.

    GIVEN: A project without a system ID
    WHEN: The user enters 9
    THEN: 9 is saved
    """
    model = ComponentDataModelFixtures.create_realistic_model(ComponentDataModelImport)
    model.set_component_value(SYSTEM_ID, 9)

    assert saved_system_id(model) == 9


def test_import_drops_mavlink2_when_the_port_is_rcin_again() -> None:
    """
    An undeterminable receiver protocol does not keep a MAVLink2 choice the flight controller contradicts.

    GIVEN: A project with the MAVLink2 receiver on SERIAL2
    WHEN: The flight controller has RCIN on SERIAL2 and several protocols enabled in RC_PROTOCOLS
    THEN: The receiver protocol becomes All, so SERIAL2 is not proposed to go back to MAVLink2
    """
    model = ComponentDataModelFixtures.create_realistic_model(ComponentDataModelImport)
    model.set_component_value(("RC Receiver", "FC Connection", "Type"), "SERIAL2")
    model.set_component_value(("RC Receiver", "FC Connection", "Protocol"), "MAVLink2")

    model.process_fc_parameters({"RC_PROTOCOLS": 514, "SERIAL2_PROTOCOL": 23}, {})

    assert model.get_component_value(("RC Receiver", "FC Connection", "Protocol")) == "All"


def test_import_follows_a_receiver_that_was_moved_to_another_port() -> None:
    """
    A single RC protocol other than the default proves that the ExpressLRS MAVLink setup is gone.

    GIVEN: A project with the MAVLink2 receiver on SERIAL2
    WHEN: The flight controller has one other RC protocol enabled and RCIN on SERIAL4
    THEN: The receiver moves to SERIAL4, and the MAVLink2 port SERIAL2 is a telemetry port
    """
    model = ComponentDataModelFixtures.create_realistic_model(ComponentDataModelImport)
    model.set_component_value(("RC Receiver", "FC Connection", "Type"), "SERIAL2")
    model.set_component_value(("RC Receiver", "FC Connection", "Protocol"), "MAVLink2")

    model.process_fc_parameters({"RC_PROTOCOLS": 512, "SERIAL2_PROTOCOL": 2, "SERIAL4_PROTOCOL": 23}, {})

    assert model.get_component_value(("RC Receiver", "FC Connection", "Type")) == "SERIAL4"
    assert model.get_component_value(("RC Receiver", "FC Connection", "Protocol")) != "MAVLink2"
    assert model.get_component_value(("Telemetry", "FC Connection", "Type")) == "SERIAL2"


@pytest.mark.parametrize("firmware", [None, "", " "])
@pytest.mark.parametrize("vehicle_type", RECEIVER_STEPS)
def test_system_id_is_derived_without_a_firmware_version(vehicle_type: str, firmware: str | None) -> None:
    """
    An unknown firmware version does not silently drop the system ID.

    GIVEN: An ELRS MAVLink receiver in a project with a missing or empty firmware version
    WHEN: The derived parameters are computed
    THEN: The current parameter name MAV_SYSID is used
    """
    derived = derived_parameters(vehicle_type, "SERIAL2", "MAVLink2", sysid=7, firmware=firmware)

    assert derived["MAV_SYSID"] == 7
    assert "SYSID_THISMAV" not in derived


@pytest.mark.parametrize(
    ("receiver", "telemetry", "valid"),
    [("MAVLink2", "MAVLink1", False), ("MAVLink2", "MAVLink2", True), ("CRSF", "MAVLink1", True)],
)
def test_a_mavlink1_radio_cannot_share_the_elrs_mavlink_receiver_port(receiver: str, telemetry: str, valid: bool) -> None:
    """
    The port of an ELRS MAVLink receiver cannot be set to another telemetry protocol.

    GIVEN: A receiver and a telemetry radio on the same serial port
    WHEN: The component data is validated
    THEN: Only a MAVLink2 receiver together with a different telemetry protocol is rejected, and the error says why
    """
    model = ComponentDataModelFixtures.create_realistic_model(ComponentDataModelValidation)

    is_valid, errors = model.validate_all_data(
        {
            ("RC Receiver", "FC Connection", "Type"): "SERIAL2",
            ("RC Receiver", "FC Connection", "Protocol"): receiver,
            ("Telemetry", "FC Connection", "Type"): "SERIAL2",
            ("Telemetry", "FC Connection", "Protocol"): telemetry,
        }
    )

    assert is_valid is valid, errors
    assert valid or "MAVLink2" in errors[0]


def test_choosing_one_after_another_id_is_kept_without_a_flight_controller() -> None:
    """
    An ID of 1 that the user enters on purpose is a choice.

    GIVEN: A project without a system ID and no flight controller
    WHEN: The user enters 9 and then changes it back to 1
    THEN: 1 is saved
    """
    model = ComponentDataModelFixtures.create_realistic_model(ComponentDataModelImport)
    model.set_component_value(SYSTEM_ID, "9")
    model.set_component_value(SYSTEM_ID, "1")

    assert saved_system_id(model) == 1


def test_an_unchanged_default_system_id_is_still_not_saved() -> None:
    """
    Writing the displayed default back, as the editor does on save, is not a choice.

    GIVEN: A project without a system ID
    WHEN: The default 1 is written back unchanged
    THEN: No system ID is saved
    """
    model = ComponentDataModelFixtures.create_realistic_model(ComponentDataModelImport)
    model.set_component_value(SYSTEM_ID, "1")

    assert saved_system_id(model) is None


@pytest.mark.parametrize("rcin_port", ["SERIAL1", "SERIAL7"])
def test_import_drops_mavlink2_when_several_protocols_are_enabled_and_rcin_is_on_another_port(rcin_port: str) -> None:
    """
    A receiver that moves to an RCIN port does not take the MAVLink2 protocol with it.

    GIVEN: A project with the MAVLink2 receiver on SERIAL2
    WHEN: The flight controller has several RC protocols enabled and RCIN on a port before or after SERIAL2
    THEN: The receiver is on the RCIN port with the protocol All, so that port is not proposed to become MAVLink2
    """
    model = ComponentDataModelFixtures.create_realistic_model(ComponentDataModelImport)
    model.set_component_value(("RC Receiver", "FC Connection", "Type"), "SERIAL2")
    model.set_component_value(("RC Receiver", "FC Connection", "Protocol"), "MAVLink2")

    model.process_fc_parameters({"RC_PROTOCOLS": 514, "SERIAL2_PROTOCOL": 2, f"{rcin_port}_PROTOCOL": 23}, {})

    assert model.get_component_value(("RC Receiver", "FC Connection", "Type")) == rcin_port
    assert model.get_component_value(("RC Receiver", "FC Connection", "Protocol")) == "All"


@pytest.mark.parametrize(("fc_parameters", "expected"), [({"MAV_SYSID": 3}, 3), ({"SYSID_THISMAV": 1}, 1), ({}, 7)])
def test_new_project_from_controller_values_does_not_keep_the_template_system_id(fc_parameters: dict, expected: int) -> None:
    """
    A new project that takes its values from the flight controller also takes its system ID.

    GIVEN: A vehicle template with system ID 7 and a flight controller that may have another ID
    WHEN: A new project is created with the values of the flight controller
    THEN: The ID of the flight controller is saved, and the template ID only if the controller has none
    """
    template = ComponentDataModelFixtures.create_realistic_model(ComponentDataModelImport)
    template.set_component_value(SYSTEM_ID, 7)
    schema = json.loads((PACKAGE_DIR / "vehicle_components_schema.json").read_text(encoding="utf-8"))
    filesystem = MagicMock()
    filesystem.vehicle_components_fs.data = template.get_component_data()
    filesystem.load_schema.return_value = schema
    filesystem.doc_dict = {}
    filesystem.file_parameters = {}
    filesystem.save_vehicle_components_json_data.return_value = (False, "")
    parameters = ParDict({name: Par(value, "") for name, value in fc_parameters.items()})
    settings = SimpleNamespace(infer_comp_specs_and_conn_from_fc_params=True)

    VehicleProjectManager(filesystem, MagicMock())._persist_imported_component_data(parameters, settings)  # pylint: disable=protected-access

    saved = filesystem.save_vehicle_components_json_data.call_args.args[0]
    assert saved["Components"]["Flight Controller"]["Specifications"]["MAVLink System ID"] == expected


@pytest.mark.parametrize("template_specifications", [{"MCU Series": "STM32H7xx"}, {"MAVLink System ID": 4}, None, "text"])
def test_applying_a_flight_controller_template_keeps_the_project_system_id(
    template_specifications: dict | str | None,
) -> None:
    """
    A component template describes the hardware, not the identity of the vehicle.

    GIVEN: A project with system ID 9
    WHEN: A flight controller template without an ID, with another ID, or without valid specifications is applied
    THEN: The project keeps ID 9 and the template itself is not modified
    """
    model = ComponentDataModelFixtures.create_realistic_model(ComponentDataModelTemplates)
    model.set_component_value(SYSTEM_ID, 9)
    template: dict = {"Product": {"Model": "Other"}}
    if template_specifications is not None:
        template["Specifications"] = template_specifications
    original = deepcopy(template)

    model.update_component("Flight Controller", template)

    assert model.get_component_value(SYSTEM_ID) == 9
    assert model.get_component_value(("Flight Controller", "Product", "Model")) == "Other"
    assert template == original


def test_a_template_system_id_is_not_taken_over_by_a_project_without_one() -> None:
    """
    A template never gives a project its system ID.

    GIVEN: A project without a system ID
    WHEN: A flight controller template with system ID 4 is applied
    THEN: The project only has the default ID, which is not saved
    """
    model = ComponentDataModelFixtures.create_empty_model(ComponentDataModelTemplates)

    model.update_component("Flight Controller", {"Specifications": {"MCU Series": "X", "MAVLink System ID": 4}})

    assert model.get_component_value(SYSTEM_ID) == 1
    saved = model.get_component_data_to_save()["Components"]["Flight Controller"]["Specifications"]
    assert saved == {"MCU Series": "X"}


def test_a_saved_component_template_has_no_system_id() -> None:
    """
    The system ID of this vehicle is not copied to other vehicles.

    GIVEN: The editor entries of a flight controller with system ID 9
    WHEN: They are extracted to be saved as a component template
    THEN: The template has the other specifications, but no system ID
    """
    model = ComponentDataModelFixtures.create_realistic_model(ComponentDataModelTemplates)

    data = model.extract_component_data_from_entries(
        "Flight Controller", {("Flight Controller", "Specifications", "MCU Series"): "STM32H7xx", SYSTEM_ID: "9"}
    )

    assert data == {"Specifications": {"MCU Series": "STM32H7xx"}}


def test_applying_a_template_does_not_change_the_displayed_system_id(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    The editor keeps showing the project system ID when a template carries another one.

    GIVEN: An editor that shows system ID 9 and an MCU series
    WHEN: A template with system ID 4 and another MCU series is applied
    THEN: Only the MCU series entry changes
    """
    manager_module = "ardupilot_methodic_configurator.frontend_tkinter_component_template_manager"
    monkeypatch.setattr(f"{manager_module}.messagebox", MagicMock())
    monkeypatch.setattr(f"{manager_module}.VehicleComponents", MagicMock())
    system_id_entry, mcu_entry = MagicMock(), MagicMock()
    entries = {SYSTEM_ID: system_id_entry, ("Flight Controller", "Specifications", "MCU Series"): mcu_entry}
    manager = ComponentTemplateManager(MagicMock(), entries, MagicMock(), MagicMock(), MagicMock())

    manager.apply_component_template(
        "Flight Controller", {"name": "T", "data": {"Specifications": {"MCU Series": "X", "MAVLink System ID": 4}}}
    )

    system_id_entry.insert.assert_not_called()
    system_id_entry.delete.assert_not_called()
    mcu_entry.insert.assert_called_once_with(0, "X")
