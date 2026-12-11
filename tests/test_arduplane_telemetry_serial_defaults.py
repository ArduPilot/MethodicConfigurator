#!/usr/bin/env python3

"""
Regression tests for generic ArduPlane telemetry serial defaults.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2026 ArduPilot Methodic Configurator contributors

SPDX-License-Identifier: GPL-3.0-or-later
"""

import json
from copy import deepcopy
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from ardupilot_methodic_configurator.backend_filesystem_configuration_steps import ConfigurationSteps
from ardupilot_methodic_configurator.data_model_configuration_step import ConfigurationStepProcessor
from ardupilot_methodic_configurator.data_model_par_dict import Par, ParDict
from ardupilot_methodic_configurator.data_model_parameter_editor import ParameterEditor

ROOT = Path(__file__).resolve().parents[1] / "ardupilot_methodic_configurator"
STEP = "07_telemetry.param"
TEMPLATES = ("empty_4.7.x", "normal_plane")


def telemetry_filesystem(connection: str, saved: ParDict | None = None) -> MagicMock:
    """Connect real Plane step calculations to the existing step processor."""
    step = json.loads((ROOT / "configuration_steps_ArduPlane.json").read_text(encoding="utf-8"))["steps"][STEP]
    calculations = ConfigurationSteps("", "ArduPlane")
    filesystem = MagicMock()
    filesystem.file_parameters = {STEP: saved if saved is not None else ParDict()}
    filesystem.configuration_steps = {STEP: step}
    filesystem.forced_parameters = calculations.forced_parameters
    filesystem.derived_parameters = calculations.derived_parameters
    filesystem.add_parameters = calculations.add_parameters
    filesystem.param_default_dict = {"RC_OPTIONS": Par(0)}
    filesystem.doc_dict = {}
    components = {"Telemetry": {"FC Connection": {"Type": connection, "Protocol": 2}}}
    filesystem.vehicle_components_fs.data = {"Components": components}
    filesystem.get_eval_variables.return_value = {"vehicle_components": components}
    filesystem.compute_forced_and_derived_parameters.side_effect = calculations.compute_forced_and_derived_parameters
    filesystem.compute_deletions.side_effect = calculations.compute_deletions
    filesystem.compute_add_parameters.side_effect = calculations.compute_add_parameters
    return filesystem


@pytest.mark.parametrize("template", TEMPLATES)
def test_generic_telemetry_step_is_empty_but_loadable(template: str) -> None:
    """GIVEN a generic Plane template, WHEN Step 07 is loaded, THEN no serial settings are prescribed."""
    path = ROOT / "vehicle_templates" / "ArduPlane" / template / STEP
    assert path.is_file()
    assert not ParDict.from_file(str(path))


@pytest.mark.parametrize("template", TEMPLATES)
@pytest.mark.parametrize("connection", ["None", *[f"SERIAL{i}" for i in range(1, 10)]])
def test_selected_telemetry_port_is_the_only_derived_setting(template: str, connection: str) -> None:
    """GIVEN an empty step and no live baud, WHEN processed, THEN only the selected protocol is derived."""
    saved = ParDict.from_file(str(ROOT / "vehicle_templates" / "ArduPlane" / template / STEP))
    filesystem = telemetry_filesystem(connection, saved)
    parameters, errors, _infos, _duplicates, _renames, derived, imported = ConfigurationStepProcessor(
        filesystem
    ).process_configuration_step(STEP, {})

    expected = {} if connection == "None" else {f"{connection}_PROTOCOL": 2}
    assert not errors
    assert not parameters
    assert {name: param.value for name, param in derived.items()} == expected
    assert imported == set()


def test_saved_baud_and_other_serial_settings_survive_unchanged_connection() -> None:
    """GIVEN saved serial settings, WHEN the connection is unchanged, THEN values and reasons are preserved."""
    saved = ParDict({"SERIAL2_BAUD": Par(115, "radio baud"), "SERIAL2_PROTOCOL": Par(2, "saved protocol")})
    filesystem = telemetry_filesystem("SERIAL2", saved)
    parameters, errors, _infos, duplicates, renames, derived, _imported = ConfigurationStepProcessor(
        filesystem
    ).process_configuration_step(STEP, {"SERIAL2_BAUD": 115, "SERIAL2_PROTOCOL": 0})

    assert not errors
    assert duplicates == set()
    assert not renames
    assert parameters["SERIAL2_BAUD"].get_new_value() == 115
    assert parameters["SERIAL2_BAUD"].change_reason == "radio baud"
    assert parameters["SERIAL2_PROTOCOL"].get_new_value() == 2
    assert derived["SERIAL2_PROTOCOL"].value == 2


def test_existing_connection_rename_moves_saved_baud_with_selected_port() -> None:
    """GIVEN a saved radio baud, WHEN telemetry changes port, THEN the existing rename workflow carries it."""
    filesystem = telemetry_filesystem("SERIAL4", ParDict({"SERIAL2_BAUD": Par(115, "radio baud")}))
    _parameters, errors, _infos, _duplicates, renames, derived, _imported = ConfigurationStepProcessor(
        filesystem
    ).process_configuration_step(STEP, {"SERIAL2_BAUD": 115, "SERIAL4_PROTOCOL": 0})

    assert not errors
    assert renames == [("SERIAL2_BAUD", "SERIAL4_BAUD")]
    assert derived["SERIAL4_PROTOCOL"].value == 2


def test_empty_step_derived_protocol_is_added_to_editor_table_model() -> None:
    """GIVEN an empty step, WHEN the editor processes it, THEN the selected protocol is shown and tracked."""
    filesystem = telemetry_filesystem("SERIAL4")
    flight_controller = MagicMock()
    flight_controller.fc_parameters = {}
    editor = ParameterEditor(STEP, flight_controller, filesystem)

    errors, _infos = editor._repopulate_configuration_step_parameters()  # pylint: disable=protected-access

    assert not errors
    assert set(editor.current_step_parameters) == {"SERIAL4_PROTOCOL"}
    assert editor.current_step_parameters["SERIAL4_PROTOCOL"].get_new_value() == 2
    assert "SERIAL4_PROTOCOL" in editor._added_parameters  # pylint: disable=protected-access


def test_saved_serial_setting_survives_without_autoimporting_unrelated_fc_values() -> None:
    """GIVEN saved settings and no telemetry, WHEN processed, THEN unrelated live values are not imported."""
    filesystem = telemetry_filesystem("None", ParDict({"SERIAL2_BAUD": Par(115, "saved radio")}))
    parameters, errors, _infos, _duplicates, _renames, derived, imported = ConfigurationStepProcessor(
        filesystem
    ).process_configuration_step(STEP, {"SERIAL2_BAUD": 115, "RC_OPTIONS": 32})

    assert not errors
    assert parameters["SERIAL2_BAUD"].get_new_value() == 115
    assert not derived
    assert imported == set()
    assert "RC_OPTIONS" not in parameters


@pytest.mark.parametrize("port", range(1, 10))
@pytest.mark.parametrize("baud", [38, 57, 115, 230])
def test_selected_port_actual_baud_is_reviewed(port: int, baud: int) -> None:
    """GIVEN live baud values, WHEN Step 07 opens, THEN only the selected port's actual baud is offered."""
    connection = f"SERIAL{port}"
    filesystem = telemetry_filesystem(connection)
    flight_controller = MagicMock()
    flight_controller.fc_parameters = {f"SERIAL{i}_BAUD": baud + i - port for i in range(1, 10)}
    flight_controller.fc_parameters[f"{connection}_PROTOCOL"] = 0
    editor = ParameterEditor(STEP, flight_controller, filesystem)
    errors, _ = editor._repopulate_configuration_step_parameters()  # pylint: disable=protected-access
    assert not errors
    assert set(editor.current_step_parameters) == {f"{connection}_PROTOCOL", f"{connection}_BAUD"}
    parameter = editor.current_step_parameters[f"{connection}_BAUD"]
    assert parameter.get_new_value() == baud
    assert parameter.change_reason == "Copied from the connected flight controller"
    assert "New Value" not in filesystem.configuration_steps[STEP]["add_parameters"][f"{connection}_BAUD"]
    flight_controller.set_param.assert_not_called()


@pytest.mark.parametrize("live", [{}, {"SERIAL1_BAUD": 57}])
def test_missing_selected_baud_is_not_invented(live: dict[str, float]) -> None:
    """GIVEN no live baud for SERIAL4, WHEN processed, THEN neither defaults nor other ports supply it."""
    filesystem = telemetry_filesystem("SERIAL4")
    filesystem.param_default_dict["SERIAL4_BAUD"] = Par(230)
    flight_controller = MagicMock(fc_parameters=live)
    editor = ParameterEditor(STEP, flight_controller, filesystem)
    editor._repopulate_configuration_step_parameters()  # pylint: disable=protected-access
    assert "SERIAL4_BAUD" not in editor.current_step_parameters


def test_saved_baud_wins_over_different_live_value_and_roundtrips(tmp_path: Path) -> None:
    """GIVEN an explicit saved baud, WHEN processed and exported, THEN its value and provenance survive reload."""
    filesystem = telemetry_filesystem("SERIAL2", ParDict({"SERIAL2_BAUD": Par(115, "pilot radio choice")}))
    flight_controller = MagicMock(fc_parameters={"SERIAL2_BAUD": 230, "SERIAL2_PROTOCOL": 0})
    editor = ParameterEditor(STEP, flight_controller, filesystem)
    editor._repopulate_configuration_step_parameters()  # pylint: disable=protected-access
    filename = tmp_path / STEP
    filesystem.export_to_param.side_effect = lambda params, *_args: params.export_to_param(str(filename))
    editor._export_current_file(annotate_doc=False)  # pylint: disable=protected-access
    reloaded = ParDict.from_file(str(filename))
    assert reloaded["SERIAL2_BAUD"].value == 115
    assert reloaded["SERIAL2_BAUD"].comment == "pilot radio choice"
    assert reloaded["SERIAL2_PROTOCOL"].value == 2
    assert not any(name.startswith(("SERIAL1_", "SERIAL4_")) for name in reloaded)
    flight_controller.set_param.assert_not_called()


@pytest.mark.skipif(not hasattr(ParameterEditor, "rebuild_current_step_parameters"), reason="Requires merged #2481")
def test_inline_selected_port_reviews_its_own_live_baud(tmp_path: Path) -> None:
    """GIVEN an empty telemetry step, WHEN its port changes inline, THEN the new port's live baud survives export."""
    filesystem = telemetry_filesystem("SERIAL2")
    flight_controller = MagicMock(
        fc_parameters={
            "SERIAL2_PROTOCOL": 0,
            "SERIAL2_BAUD": 57,
            "SERIAL4_PROTOCOL": 5,
            "SERIAL4_BAUD": 230,
            "SERIAL1_PROTOCOL": 23,
            "SERIAL1_BAUD": 115,
        }
    )
    editor = ParameterEditor(STEP, flight_controller, filesystem)
    rebuild = getattr(editor, "rebuild_current_step_parameters", lambda: pytest.fail("Requires #2481"))
    assert callable(rebuild)
    rebuild()
    assert editor.current_step_parameters["SERIAL2_BAUD"].get_new_value() == 57
    filesystem.vehicle_components_fs.data["Components"]["Telemetry"]["FC Connection"]["Type"] = "SERIAL4"
    rebuild()
    assert editor.current_step_parameters["SERIAL4_BAUD"].get_new_value() == 230
    assert editor.current_step_parameters["SERIAL4_PROTOCOL"].get_new_value() == 2
    assert "SERIAL1_PROTOCOL" not in editor.current_step_parameters
    path = tmp_path / STEP
    filesystem.export_to_param.side_effect = lambda params, *_args: params.export_to_param(str(path))
    editor._export_current_file(annotate_doc=False)  # pylint: disable=protected-access
    saved = ParDict.from_file(str(path))
    assert saved["SERIAL4_BAUD"].value == 230
    assert saved["SERIAL4_PROTOCOL"].value == 2
    assert not any(name.startswith("SERIAL1_") for name in saved)
    flight_controller.set_param.assert_not_called()


@pytest.mark.skipif(not hasattr(ParameterEditor, "rebuild_current_step_parameters"), reason="Requires merged #2481")
def test_inline_port_change_keeps_saved_baud_provenance(tmp_path: Path) -> None:
    """GIVEN saved radio settings, WHEN the port changes and is saved, THEN baud ownership and reason follow it."""
    filesystem = telemetry_filesystem(
        "SERIAL2",
        ParDict(
            {
                "SERIAL2_BAUD": Par(115, "radio setting"),
                "SERIAL2_PROTOCOL": Par(2, "telemetry"),
            }
        ),
    )
    flight_controller = MagicMock(
        fc_parameters={
            "SERIAL2_PROTOCOL": 2,
            "SERIAL2_BAUD": 57,
            "SERIAL4_PROTOCOL": 0,
            "SERIAL4_BAUD": 230,
        }
    )
    editor = ParameterEditor(STEP, flight_controller, filesystem)
    rebuild = getattr(editor, "rebuild_current_step_parameters", lambda: pytest.fail("Requires #2481"))
    assert callable(rebuild)
    rebuild()
    filesystem.vehicle_components_fs.data["Components"]["Telemetry"]["FC Connection"]["Type"] = "SERIAL4"
    rebuild()
    assert editor.current_step_parameters["SERIAL4_BAUD"].get_new_value() == 115
    assert editor.current_step_parameters["SERIAL4_BAUD"].change_reason == "radio setting"
    path = tmp_path / STEP
    filesystem.export_to_param.side_effect = lambda params, *_args: params.export_to_param(str(path))
    editor._export_current_file(annotate_doc=False)  # pylint: disable=protected-access
    saved = ParDict.from_file(str(path))
    assert saved["SERIAL4_BAUD"].value == 115
    assert saved["SERIAL4_BAUD"].comment == "radio setting"
    assert "SERIAL2_BAUD" not in saved


@pytest.mark.skipif(not hasattr(ParameterEditor, "preview_connection_change"), reason="Requires merged #2481")
def test_inline_port_preview_retains_receiver_ownership_and_conflicts() -> None:
    """GIVEN a receiver-owned destination with saved baud, WHEN telemetry proposes it, THEN ownership and conflicts remain."""
    filesystem = telemetry_filesystem("SERIAL2", ParDict({"SERIAL2_BAUD": Par(57), "SERIAL1_BAUD": Par(115)}))
    components = filesystem.vehicle_components_fs.data["Components"]
    components["RC Receiver"] = {"FC Connection": {"Type": "SERIAL1", "Protocol": 23}}
    flight_controller = MagicMock(fc_parameters={"SERIAL2_BAUD": 57, "SERIAL2_PROTOCOL": 0, "SERIAL1_BAUD": 115})
    editor = ParameterEditor(STEP, flight_controller, filesystem)
    rebuild = getattr(editor, "rebuild_current_step_parameters", lambda: pytest.fail("Requires #2481"))
    assert callable(rebuild)
    rebuild()
    proposed = deepcopy(components)
    proposed["Telemetry"]["FC Connection"]["Type"] = "SERIAL1"
    preview = getattr(editor, "preview_connection_change", lambda _components: pytest.fail("Requires #2481"))
    assert callable(preview)
    change = preview(proposed)
    assert change is not None
    assert "RC Receiver" in change.destination_owners
    assert ("SERIAL2_BAUD", "SERIAL1_BAUD") in change.conflicts
    assert components["Telemetry"]["FC Connection"]["Type"] == "SERIAL2"
    assert filesystem.file_parameters[STEP]["SERIAL1_BAUD"].value == 115
    flight_controller.set_param.assert_not_called()


def test_absent_telemetry_does_not_add_baud_from_live_ports() -> None:
    """GIVEN no Telemetry component, WHEN add rules run, THEN live UARTs do not select a telemetry assignment."""
    filesystem = telemetry_filesystem("None")
    variables = {"vehicle_components": {}, "fc_parameters": {f"SERIAL{i}_BAUD": 57 for i in range(1, 10)}}
    filesystem.compute_add_parameters(STEP, filesystem.configuration_steps[STEP], variables)
    assert not filesystem.add_parameters
