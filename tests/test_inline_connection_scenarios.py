#!/usr/bin/env python3

"""
Serial-port detour and deleted-derived-row scenarios for the inline component editor.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2026 Amilcar Lucas

SPDX-License-Identifier: GPL-3.0-or-later
"""

from logging import WARNING
from pathlib import Path
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast
from unittest.mock import MagicMock

import pytest

from ardupilot_methodic_configurator.backend_filesystem_configuration_steps import ConfigurationSteps
from ardupilot_methodic_configurator.data_model_par_dict import Par, ParDict
from ardupilot_methodic_configurator.data_model_parameter_editor import ParameterEditor
from ardupilot_methodic_configurator.frontend_tkinter_parameter_editor import ParameterEditorWindow

if TYPE_CHECKING:
    from ardupilot_methodic_configurator.data_model_ardupilot_parameter import ArduPilotParameter

# pylint: disable=protected-access, too-many-lines

STEP = "10_telemetry.param"


class Session:
    """Drive a ParameterEditor through the same calls the inline component editor makes."""

    def __init__(self) -> None:
        self.fs = MagicMock()
        self.fs.doc_dict = {}
        self.fs.forced_parameters = {}
        self.fs.derived_parameters = {}
        self.fs.vehicle_components_fs.has_unsaved_changes.return_value = False
        self.fs.compute_forced_and_derived_parameters.return_value = ("", "")
        self.fs.compute_deletions.return_value = set()
        self.fc = MagicMock()
        self.fc.master = None
        self.fc.fc_parameters = {}
        self.components: dict[str, str | dict] = {"port": "SERIAL1", "other": "initial"}
        self.fs.vehicle_components_fs.data = {"Components": self.components}
        self.fs.configuration_steps = {STEP: {"rename_connection": "vehicle_components['port']"}}
        self.fs.file_parameters = {
            STEP: ParDict(
                {
                    "SERIAL1_PROTOCOL": Par(2.0, "saved protocol"),
                    "SERIAL1_BAUD": Par(57.0, "saved baud"),
                    "BRD_SER1_RTSCTS": Par(1.0, "saved flow control"),
                    "OTHER": Par(4.0, "unrelated"),
                }
            )
        }
        self.editor = ParameterEditor(STEP, self.fc, self.fs)
        self.editor._config_step_processor.variables = {"vehicle_components": self.components}
        self.editor.rebuild_current_step_parameters()
        self.ui = MagicMock()
        self.window = cast("ParameterEditorWindow", SimpleNamespace(parameter_editor=self.editor, ui=self.ui))

    @property
    def rows(self) -> dict[str, "ArduPilotParameter"]:
        return self.editor.current_step_parameters

    def value(self, name: str) -> float:
        return self.rows[name].get_new_value()

    def confirm(self, port: str) -> bool:
        """Ask the window to confirm the proposed connection."""
        change = self.editor.preview_connection_change({**self.components, "port": port})
        assert change is not None
        return ParameterEditorWindow._confirm_connection_change(self.window, change)

    def conflicts(self, port: str) -> tuple[tuple[str, str], ...]:
        change = self.editor.preview_connection_change({**self.components, "port": port})
        return () if change is None else change.conflicts

    def select(self, port: str, *, disable_previous: bool = True) -> None:
        """Apply a port selection with the requested previous-port setting."""
        proposed = {**self.components, "port": port}
        change = self.editor.preview_connection_change(proposed)
        self.ui.ask_yesno.return_value = disable_previous
        old_serial = ParameterEditorWindow._confirm_old_serial_protocol(self.window, change)
        self.editor.update_vehicle_components(proposed)
        self.editor.rebuild_current_step_parameters()
        ParameterEditorWindow._restore_old_serial_protocol(self.window, old_serial)

    def save(self) -> ParDict:
        self.editor._export_current_file(annotate_doc=False)
        return cast("ParDict", self.fs.file_parameters[STEP])

    def reopen(self, directory: Path) -> None:
        """Reload the saved step through the parameter file format."""
        step_path = str(directory / STEP)
        self.save().export_to_param(step_path)
        self.fs.file_parameters[STEP] = ParDict.load_param_file_into_dict(step_path)
        self.load_step()

    def load_step(self) -> None:
        """Open a fresh editor on the current step data."""
        self.editor = ParameterEditor(STEP, self.fc, self.fs)
        self.window.parameter_editor = self.editor
        self.editor._config_step_processor.variables = {"vehicle_components": self.components}
        self.editor.rebuild_current_step_parameters()

    def derive_selected_port_protocol(self, **protocols: float) -> None:
        """Derive the protocol for the selected serial port, defaulting to MAVLink 2."""
        self.fs.configuration_steps[STEP]["derived_parameters"] = {}

        def compute(*_args: object) -> tuple[str, str]:
            port = str(self.components["port"])
            self.fs.derived_parameters[STEP] = (
                ParDict({f"{port}_PROTOCOL": Par(protocols.get(port, 2.0), "selected protocol")})
                if port.startswith("SERIAL")
                else ParDict()
            )
            return "", ""

        self.fs.compute_forced_and_derived_parameters.side_effect = compute


@pytest.fixture(name="session")
def session_fixture() -> Session:
    return Session()


def test_gnss_can_test_a_serial_port_used_by_the_rc_receiver(session: Session) -> None:
    """
    Allow a temporary GNSS protocol in this step.

    GIVEN: A GNSS step with no port selected and an RC receiver using SERIAL2
    WHEN: The user selects SERIAL2 for a direct GNSS receiver
    THEN: The editor stages GPS mode without a port ownership warning.
    """
    session.components["port"] = "None"
    session.components["RC Receiver"] = {"FC Connection": {"Type": "SERIAL2", "Protocol": "CRSF"}}
    session.fs.get_component.return_value = "GNSS Receiver"
    session.fs.file_parameters[STEP] = ParDict({"OTHER": Par(4.0)})
    session.derive_selected_port_protocol(SERIAL2=5.0)
    session.load_step()

    assert session.confirm("SERIAL2")
    session.select("SERIAL2")

    session.ui.show_warning.assert_not_called()
    assert session.value("SERIAL2_PROTOCOL") == 5.0


@pytest.mark.parametrize("inactive_rule", [False, True], ids=["no-rule", "inactive-rule"])
def test_telemetry_can_select_a_serial_port_shared_with_the_rc_receiver(session: Session, inactive_rule: bool) -> None:
    """
    Allow the existing telemetry and RC receiver pairing.

    GIVEN: The RC receiver uses SERIAL2 and the telemetry step has no serial settings to move
    WHEN: The user selects SERIAL2 for telemetry
    THEN: The editor allows the selection without staging a protocol.
    """
    session.components["port"] = "None"
    session.components["RC Receiver"] = {"FC Connection": {"Type": "SERIAL2", "Protocol": "CRSF"}}
    session.fs.get_component.return_value = "Telemetry"
    session.fs.file_parameters[STEP] = ParDict({"OTHER": Par(4.0)})
    if inactive_rule:
        session.fs.configuration_steps[STEP]["derived_parameters"] = {
            "SERIAL2_PROTOCOL": {
                "if": "vehicle_components['port'] == 'SERIAL3'",
                "New Value": "2",
                "Change Reason": "Use MAVLink 2",
            },
        }
        rules = ConfigurationSteps("", "ArduCopter")
        session.fs.derived_parameters = rules.derived_parameters
        session.fs.compute_forced_and_derived_parameters.side_effect = rules.compute_forced_and_derived_parameters
    session.load_step()

    assert session.confirm("SERIAL2")
    session.select("SERIAL2")

    session.ui.show_warning.assert_not_called()
    assert "SERIAL2_PROTOCOL" not in session.rows


@pytest.mark.parametrize("protocol_source", ["saved", "derived"])
def test_telemetry_can_stage_a_protocol_on_the_rc_receiver_port(session: Session, protocol_source: str) -> None:
    """
    Allow telemetry to use a different protocol in its own step.

    GIVEN: The RC receiver uses SERIAL2 and the telemetry step would stage a protocol there
    WHEN: The user tries to move telemetry from SERIAL1 to SERIAL2
    THEN: The editor stages the telemetry protocol without a port ownership warning.
    """
    session.components["RC Receiver"] = {"FC Connection": {"Type": "SERIAL2", "Protocol": "CRSF"}}
    session.fs.get_component.return_value = "Telemetry"
    if protocol_source == "derived":
        session.fs.file_parameters[STEP].pop("SERIAL1_PROTOCOL")
        session.derive_selected_port_protocol()
        session.fs.configuration_steps[STEP]["derived_parameters"]["SERIAL2_PROTOCOL"] = {
            "if": "vehicle_components['port'] == 'SERIAL2'",
            "New Value": "2",
            "Change Reason": "Use MAVLink 2",
        }
    session.load_step()

    assert session.confirm("SERIAL2")
    session.select("SERIAL2")

    session.ui.show_warning.assert_not_called()
    assert session.value("SERIAL2_PROTOCOL") == 2.0


def test_hidden_saved_baud_blocks_the_whole_serial_move(session: Session) -> None:
    """
    Block a move when the destination baud would remain in place.

    GIVEN: A step rule hides the destination's saved baud until that port is selected
    WHEN: The user tries to move the connection to the destination
    THEN: The editor reports the baud conflict before any rows move.
    """
    session.fs.file_parameters[STEP]["SERIAL2_BAUD"] = Par(115.0)
    session.fs.configuration_steps[STEP]["delete_parameters"] = {
        "SERIAL2_BAUD": {"if": "vehicle_components['port'] == 'SERIAL1'"},
    }
    rules = ConfigurationSteps("", "ArduCopter")
    session.fs.compute_deletions.side_effect = rules.compute_deletions
    session.load_step()
    assert "SERIAL2_BAUD" not in session.rows
    session.ui.ask_yesno.return_value = True

    allowed = session.confirm("SERIAL2")

    assert not allowed
    assert "SERIAL1_BAUD → SERIAL2_BAUD" in session.ui.show_warning.call_args.args[1]
    session.ui.ask_yesno.assert_not_called()


@pytest.mark.parametrize("return_to_old_port", [False, True], ids=["save-disabled", "reselect"])
def test_confirming_disable_applies_to_a_manually_added_protocol(session: Session, return_to_old_port: bool) -> None:
    """
    Disable the protocol row the user added.

    GIVEN: The user added SERIAL1_PROTOCOL to the step and has yet to save it
    WHEN: The user moves to SERIAL2 and confirms disabling SERIAL1
    THEN: The previous port's protocol is disabled and can be restored by reselecting it.
    """
    session.fs.file_parameters[STEP].pop("SERIAL1_PROTOCOL")
    session.fs.param_default_dict = ParDict({"SERIAL1_PROTOCOL": Par(2.0)})
    session.fs.doc_dict = {"SERIAL1_PROTOCOL": {}}
    session.load_step()
    assert session.editor.add_parameter_to_current_file("SERIAL1_PROTOCOL")

    assert session.confirm("SERIAL2")
    session.select("SERIAL2")

    assert "Set SERIAL1_PROTOCOL to -1" in session.ui.ask_yesno.call_args.args[1]
    assert session.value("SERIAL1_PROTOCOL") == -1.0
    if return_to_old_port:
        assert session.confirm("SERIAL1")
        session.select("SERIAL1")
    assert session.save()["SERIAL1_PROTOCOL"].value == (2.0 if return_to_old_port else -1.0)


@pytest.mark.parametrize("reopen", [False, True], ids=["current-session", "reopened"])
def test_port_change_via_none_preserves_unrelated_serial_rows(session: Session, tmp_path: Path, reopen: bool) -> None:
    """
    Move only the selected serial port's settings.

    GIVEN: SERIAL1 has baud and flow control rows but no protocol, while SERIAL2 has its own protocol
    WHEN: The user changes the connection from SERIAL1 to None and then SERIAL3
    THEN: The original port's settings move to SERIAL3 and SERIAL2 keeps its protocol.
    """
    files = session.fs.file_parameters[STEP]
    files.pop("SERIAL1_PROTOCOL")
    files["SERIAL2_PROTOCOL"] = Par(23.0, "RCIN")
    session.load_step()

    assert session.confirm("None")
    session.select("None")
    if reopen:
        session.reopen(tmp_path)
        assert not session.editor.has_unsaved_changes()
        assert session.rows["BRD_SER1_RTSCTS"].change_reason == "saved flow control"
    assert session.confirm("SERIAL3")
    session.select("SERIAL3")

    saved = session.save()
    assert saved["SERIAL3_BAUD"].value == 57.0
    assert saved["BRD_SER3_RTSCTS"].value == 1.0
    assert saved["SERIAL2_PROTOCOL"] == Par(23.0, "RCIN")
    assert "SERIAL3_PROTOCOL" not in saved
    assert "SERIAL1_BAUD" not in saved


@pytest.mark.parametrize("save_deselection", [False, True])
@pytest.mark.parametrize("disable_previous", [False, True])
def test_serial_settings_follow_the_port_after_a_none_detour(
    session: Session, save_deselection: bool, disable_previous: bool
) -> None:
    """GIVEN an edited SERIAL1 baud, WHEN the port goes to None and then SERIAL2, THEN baud and flow control follow SERIAL2."""
    session.editor.update_parameter_value("SERIAL1_BAUD", "115")

    session.select("None", disable_previous=disable_previous)
    if save_deselection:
        session.save()
    session.select("SERIAL2")
    saved = session.save()

    assert saved["SERIAL1_PROTOCOL"].value == (-1.0 if disable_previous else 2.0)
    assert saved["SERIAL2_BAUD"].value == 115.0
    assert saved["BRD_SER2_RTSCTS"].value == 1.0
    assert saved["OTHER"].value == 4.0
    assert "SERIAL1_BAUD" not in saved
    assert "BRD_SER1_RTSCTS" not in saved


@pytest.mark.parametrize("intermediate", ["None", "CAN1"])
@pytest.mark.parametrize("save_intermediate", [False, True])
def test_serial_rows_follow_their_owner_across_a_nonserial_selection(
    session: Session, intermediate: str, save_intermediate: bool
) -> None:
    """GIVEN SERIAL1 rows incl. options, WHEN a non-serial detour precedes SERIAL4, THEN every row follows to SERIAL4."""
    session.fs.file_parameters[STEP]["SERIAL1_OPTIONS"] = Par(8.0)
    session.editor.rebuild_current_step_parameters()
    session.editor.update_parameter_value("SERIAL1_BAUD", "115")

    session.select(intermediate)
    if save_intermediate:
        session.save()
    session.select("SERIAL4")
    saved = session.save()

    assert saved["SERIAL1_PROTOCOL"].value == -1.0
    assert saved["SERIAL4_PROTOCOL"].value == 2.0
    assert saved["SERIAL4_BAUD"].value == 115.0
    assert saved["BRD_SER4_RTSCTS"].value == 1.0
    assert saved["SERIAL4_OPTIONS"].value == 8.0
    assert "SERIAL1_BAUD" not in saved
    assert saved["OTHER"].value == 4.0


@pytest.mark.parametrize("save_intermediate", [False, True])
def test_serial_rows_follow_the_owner_after_two_moves(session: Session, save_intermediate: bool) -> None:
    """GIVEN an unsaved move to SERIAL2, WHEN None and SERIAL3 follow, THEN SERIAL3 owns the rows and SERIAL2 is disabled."""
    session.editor.update_parameter_value("SERIAL1_BAUD", "115")
    selection = session.editor.upload_selection
    selection.set("SERIAL1_BAUD", selected=False)

    session.select("SERIAL2")
    assert not selection.get("SERIAL2_BAUD", session.rows["SERIAL2_BAUD"], True)
    session.select("None")
    if save_intermediate:
        session.save()
    session.select("SERIAL3")
    saved = session.save()

    assert saved["SERIAL2_PROTOCOL"].value == -1.0
    assert saved["SERIAL3_PROTOCOL"].value == 2.0
    assert saved["SERIAL3_BAUD"].value == 115.0
    assert not selection.get("SERIAL3_BAUD", session.rows["SERIAL3_BAUD"], True)
    assert saved["BRD_SER3_RTSCTS"].value == 1.0
    assert "SERIAL1_BAUD" not in saved


@pytest.mark.parametrize("save_deselection", [False, True])
def test_returning_to_a_disabled_serial_port_reactivates_it(session: Session, save_deselection: bool) -> None:
    """GIVEN SERIAL1 disabled by deselection, WHEN SERIAL1 is selected again, THEN its protocol is active again."""
    session.select("None")
    assert session.value("SERIAL1_PROTOCOL") == -1.0
    if save_deselection:
        session.save()

    session.select("SERIAL1")

    assert session.save()["SERIAL1_PROTOCOL"].value == 2.0


def test_deleted_baud_follows_port_changes(session: Session) -> None:
    """GIVEN a removed baud row, WHEN moving the component, THEN the row stays deleted."""
    session.editor.delete_parameter_from_current_file("SERIAL1_BAUD")
    session.select("SERIAL2")
    assert "SERIAL2_BAUD" not in session.rows
    session.select("SERIAL3")
    assert "SERIAL3_BAUD" not in session.save()


def test_keeping_the_old_protocol_leaves_the_file_clean(session: Session) -> None:
    """GIVEN the user declines disabling the old port, WHEN returning to it, THEN nothing is unsaved."""
    session.select("None", disable_previous=False)
    session.select("SERIAL1")

    confirm = MagicMock(return_value=True)
    assert not session.editor.handle_write_changes_workflow(annotate_params_into_files=False, ask_user_confirmation=confirm)
    confirm.assert_not_called()
    session.fs.export_to_param.assert_not_called()


@pytest.mark.parametrize(("disable_previous", "expected"), [(False, 2.0), (True, -1.0)])
def test_saving_after_a_port_detour_writes_the_retained_protocol(
    session: Session, disable_previous: bool, expected: float
) -> None:
    """GIVEN a newly retained protocol, WHEN accepting the save prompt, THEN its value is written to the step."""
    session.select("SERIAL2")
    session.select("None", disable_previous=disable_previous)
    session.select("SERIAL1")

    confirm = MagicMock(return_value=True)
    assert session.editor.handle_write_changes_workflow(annotate_params_into_files=False, ask_user_confirmation=confirm)

    confirm.assert_called_once()
    session.fs.export_to_param.assert_called_once()
    written = session.fs.export_to_param.call_args.args[0]
    assert written["SERIAL2_PROTOCOL"].value == expected
    assert not session.editor.has_unsaved_changes()
    session.editor.rebuild_current_step_parameters()
    assert not session.editor.has_unsaved_changes()


def test_saving_component_changes_also_writes_a_disabled_derived_protocol(session: Session) -> None:
    """GIVEN a derived protocol was disabled on departure, WHEN saving, THEN the parameter file is also written."""
    del session.fs.file_parameters[STEP]["SERIAL1_PROTOCOL"]
    session.derive_selected_port_protocol()
    session.editor.rebuild_current_step_parameters()
    session.select("None")
    session.fs.vehicle_components_fs.has_unsaved_changes.return_value = True

    confirm = MagicMock(return_value=True)
    assert session.editor.handle_write_changes_workflow(annotate_params_into_files=False, ask_user_confirmation=confirm)

    confirm.assert_called_once()
    session.fs.export_to_param.assert_called_once()
    written = session.fs.export_to_param.call_args.args[0]
    assert written["SERIAL1_PROTOCOL"].value == -1.0
    assert not session.editor.has_unsaved_changes()


def test_failed_protocol_retirement_leaves_no_new_row_to_save(session: Session) -> None:
    """GIVEN a forced protocol, WHEN disabling it fails, THEN the newly created row is discarded."""
    session.fs.forced_parameters[STEP] = ParDict({"SERIAL2_PROTOCOL": Par(2.0)})

    assert not session.editor.retire_serial_protocol("SERIAL2", Par(2.0), disable=True)

    assert "SERIAL2_PROTOCOL" not in session.editor.get_parameters_as_par_dict()
    assert not session.editor.has_unsaved_changes()


def test_a_detour_reports_an_occupied_destination_but_allows_the_return(session: Session) -> None:
    """GIVEN SERIAL2 already configured, WHEN moving SERIAL1 there, THEN conflicts are listed; returning is allowed."""
    session.fs.file_parameters[STEP]["SERIAL2_BAUD"] = Par(9.0, "independent")
    session.editor.rebuild_current_step_parameters()

    assert ("SERIAL1_BAUD", "SERIAL2_BAUD") in session.conflicts("SERIAL2")

    session.select("None")
    assert session.conflicts("SERIAL1") == ()


def test_saving_a_pending_destination_deletion_allows_the_whole_connection_to_move(session: Session) -> None:
    """GIVEN a saved destination row, WHEN deleting it, THEN the connection can move after saving the deletion."""
    session.fs.file_parameters[STEP]["SERIAL2_BAUD"] = Par(9.0, "independent")
    session.editor.rebuild_current_step_parameters()
    session.editor.delete_parameter_from_current_file("SERIAL2_BAUD")
    session.ui.ask_yesno.return_value = True

    assert not session.confirm("SERIAL2")
    session.ui.ask_yesno.assert_not_called()
    assert "Save the pending parameter deletions" in session.ui.show_warning.call_args.args[1]
    assert session.value("SERIAL1_BAUD") == 57.0
    assert "SERIAL2_BAUD" not in session.save()

    assert session.confirm("SERIAL2")
    session.select("SERIAL2")

    assert session.value("SERIAL2_BAUD") == 57.0
    assert session.value("BRD_SER2_RTSCTS") == 1.0
    assert session.value("SERIAL2_PROTOCOL") == 2.0
    assert "SERIAL1_BAUD" not in session.rows


def test_rebuild_keeps_both_values_when_a_rename_destination_was_added_manually(session: Session) -> None:
    """GIVEN a manually added destination row, WHEN a rebuild attempts a rename, THEN both values survive."""
    session.fc.fc_parameters["SERIAL2_BAUD"] = 9.0
    assert session.editor.add_parameter_to_current_file("SERIAL2_BAUD")
    proposed = {**session.components, "port": "SERIAL2"}
    assert session.conflicts("SERIAL2") == (("SERIAL1_BAUD", "SERIAL2_BAUD"),)

    session.editor.update_vehicle_components(proposed)
    session.editor.rebuild_current_step_parameters()

    assert session.value("SERIAL1_BAUD") == 57.0
    assert session.value("SERIAL2_BAUD") == 9.0


@pytest.mark.parametrize("disable_previous", [False, True])
@pytest.mark.parametrize("save_intermediate", [False, True])
def test_returning_to_the_previous_port_carries_the_active_protocol_edit(
    session: Session, disable_previous: bool, save_intermediate: bool
) -> None:
    """GIVEN an edited active protocol, WHEN returning directly to a retained port, THEN the edit follows the connection."""
    session.select("SERIAL2", disable_previous=disable_previous)
    if save_intermediate:
        session.save()
    session.editor.update_parameter_value("SERIAL2_PROTOCOL", "5")
    session.ui.ask_yesno.return_value = True

    assert session.confirm("SERIAL1")
    session.select("SERIAL1", disable_previous=False)

    assert session.value("SERIAL1_PROTOCOL") == 5.0
    assert session.value("SERIAL2_PROTOCOL") == 5.0


def test_returning_to_a_retained_protocol_still_checks_other_destination_rows(session: Session) -> None:
    """GIVEN an independent baud row on the retained port, WHEN returning, THEN the baud conflict still blocks the change."""
    session.select("SERIAL2")
    session.fc.fc_parameters["SERIAL1_BAUD"] = 9.0
    assert session.editor.add_parameter_to_current_file("SERIAL1_BAUD")

    assert session.conflicts("SERIAL1") == (("SERIAL2_BAUD", "SERIAL1_BAUD"),)


@pytest.mark.parametrize(("disable_previous", "retained_value"), [(False, 2.0), (True, -1.0)])
def test_moving_a_saved_connection_leaves_the_earlier_port_in_place(
    session: Session, tmp_path: Path, disable_previous: bool, retained_value: float
) -> None:
    """GIVEN a saved protocol edit, WHEN reopening and moving the port, THEN its edited protocol follows it."""
    session.select("SERIAL2", disable_previous=disable_previous)
    session.editor.update_parameter_value("SERIAL2_PROTOCOL", "1")
    session.rows["SERIAL2_PROTOCOL"].set_change_reason("Use MAVLink 1")
    session.reopen(tmp_path)

    session.select("SERIAL3", disable_previous=False)

    saved = session.save()
    assert saved["SERIAL1_PROTOCOL"].value == retained_value
    assert saved["SERIAL2_PROTOCOL"] == Par(1.0, "Use MAVLink 1")
    assert saved["SERIAL3_PROTOCOL"] == Par(1.0, "Use MAVLink 1")
    assert saved["SERIAL3_BAUD"].value == 57.0


@pytest.mark.parametrize("with_serial_settings", [True, False])
def test_returning_to_a_saved_disabled_port_after_reopen_restores_the_protocol(
    session: Session, tmp_path: Path, with_serial_settings: bool
) -> None:
    """GIVEN a saved disabled destination port, WHEN reopening and returning, THEN it takes the active protocol."""
    if not with_serial_settings:
        del session.fs.file_parameters[STEP]["SERIAL1_BAUD"]
        del session.fs.file_parameters[STEP]["BRD_SER1_RTSCTS"]
        session.editor.rebuild_current_step_parameters()
    session.select("SERIAL2")
    session.editor.update_parameter_value("SERIAL2_PROTOCOL", "1")
    session.rows["SERIAL2_PROTOCOL"].set_change_reason("Use MAVLink 1")
    session.reopen(tmp_path)
    session.ui.ask_yesno.reset_mock()

    assert session.confirm("SERIAL1")
    assert session.ui.ask_yesno.call_args.args[0] == "Change connection?"
    session.select("SERIAL1")
    session.reopen(tmp_path)

    session.ui.show_warning.assert_not_called()
    assert session.save()["SERIAL1_PROTOCOL"] == Par(1.0, "Use MAVLink 1")
    assert session.value("SERIAL2_PROTOCOL") == -1.0
    if with_serial_settings:
        assert session.value("SERIAL1_BAUD") == 57.0


@pytest.mark.parametrize("derived", [False, True], ids=["editable", "manual-override"])
def test_edited_protocol_from_a_reactivated_port_survives_another_move(
    session: Session, tmp_path: Path, derived: bool
) -> None:
    """GIVEN a reactivated port with an edited protocol, WHEN moving again before saving, THEN the edit follows."""
    if derived:
        session.derive_selected_port_protocol()
        session.editor.rebuild_current_step_parameters()
    session.select("SERIAL2")
    if derived:
        session.rows["SERIAL2_PROTOCOL"].set_manual_override(True)
    session.editor.update_parameter_value("SERIAL2_PROTOCOL", "1")
    session.rows["SERIAL2_PROTOCOL"].set_change_reason("Use MAVLink 1")
    session.reopen(tmp_path)
    assert session.confirm("SERIAL1")
    session.select("SERIAL1")
    assert session.value("SERIAL1_PROTOCOL") == 1.0
    session.editor.update_parameter_value("SERIAL1_PROTOCOL", "2")
    session.rows["SERIAL1_PROTOCOL"].set_change_reason("Switch to MAVLink 2")
    session.editor.rebuild_current_step_parameters()

    assert session.confirm("SERIAL3")
    session.select("SERIAL3")
    session.editor.rebuild_current_step_parameters()

    saved = session.save()
    expected_reason = "@manual_override Switch to MAVLink 2" if derived else "Switch to MAVLink 2"
    assert saved["SERIAL3_PROTOCOL"] == Par(2.0, expected_reason)
    assert saved["SERIAL3_BAUD"].value == 57.0
    assert saved["SERIAL1_PROTOCOL"].value == -1.0
    assert saved["SERIAL2_PROTOCOL"].value == -1.0


def test_reopening_preserves_port_reactivation_after_editing_the_disable_reason(session: Session, tmp_path: Path) -> None:
    """
    Keep the disabled port eligible for reactivation after a comment edit.

    GIVEN: The user disabled an old port and reopened the step
    WHEN: The user edits the disable reason, saves, and reopens before returning to that port
    THEN: The editor restores the protocol and keeps the reason editable.
    """
    session.select("SERIAL2")
    session.reopen(tmp_path)
    assert session.editor.set_change_reason("SERIAL1_PROTOCOL", "Free this port while testing")
    session.reopen(tmp_path)
    assert session.rows["SERIAL1_PROTOCOL"].change_reason == "Free this port while testing"
    session.ui.ask_yesno.return_value = True

    assert session.confirm("SERIAL1")
    session.select("SERIAL1")

    assert session.value("SERIAL1_PROTOCOL") == 2.0
    assert session.value("SERIAL2_PROTOCOL") == -1.0


def test_returning_to_a_saved_disabled_port_still_checks_other_destination_rows(session: Session, tmp_path: Path) -> None:
    """GIVEN a disabled port with an independent baud row, WHEN returning, THEN the baud conflict still blocks the move."""
    session.select("SERIAL2")
    session.fc.fc_parameters["SERIAL1_BAUD"] = 9.0
    assert session.editor.add_parameter_to_current_file("SERIAL1_BAUD")
    session.reopen(tmp_path)

    assert session.conflicts("SERIAL1") == (("SERIAL2_BAUD", "SERIAL1_BAUD"),)


@pytest.mark.parametrize("reopen", [False, True], ids=["current-session", "reopened"])
def test_returning_to_a_disabled_port_preserves_the_receiver_step(session: Session, tmp_path: Path, reopen: bool) -> None:
    """GIVEN a receiver uses a disabled telemetry port, WHEN returning, THEN each step keeps its own protocol."""
    session.select("SERIAL2")
    session.components["RC Receiver"] = {"FC Connection": {"Type": "SERIAL1", "Protocol": "All"}}
    receiver_step = "05_remote_controller_receiver.param"
    session.fs.file_parameters[receiver_step] = ParDict({"SERIAL1_PROTOCOL": Par(23.0, "RCIN")})
    if reopen:
        session.reopen(tmp_path)
    assert session.confirm("SERIAL1")
    session.select("SERIAL1")

    session.ui.show_warning.assert_not_called()
    assert session.save()["SERIAL1_PROTOCOL"].value == 2.0
    assert session.fs.file_parameters[receiver_step]["SERIAL1_PROTOCOL"].value == 23.0


def test_returning_to_the_same_port_after_saving_and_reopening_a_none_detour(session: Session, tmp_path: Path) -> None:
    """GIVEN a saved disabled port with no connection selected, WHEN reopening and returning, THEN it is reactivated."""
    session.editor.update_parameter_value("SERIAL1_PROTOCOL", "1")
    session.rows["SERIAL1_PROTOCOL"].set_change_reason("Use MAVLink 1")
    session.select("None")
    session.reopen(tmp_path)

    assert session.confirm("SERIAL1")
    session.select("SERIAL1")
    session.reopen(tmp_path)

    assert session.save()["SERIAL1_PROTOCOL"] == Par(1.0, "Use MAVLink 1")


@pytest.mark.parametrize("disable_previous", [False, True])
def test_moving_after_reopening_a_none_detour_uses_the_most_recent_port(
    session: Session, tmp_path: Path, disable_previous: bool
) -> None:
    """GIVEN two retained ports, WHEN reopening a deselected step and moving, THEN the latest protocol follows."""
    session.select("SERIAL2", disable_previous=False)
    session.editor.update_parameter_value("SERIAL2_PROTOCOL", "1")
    session.rows["SERIAL2_PROTOCOL"].set_change_reason("Use MAVLink 1")
    session.reopen(tmp_path)
    session.select("None", disable_previous=disable_previous)
    session.reopen(tmp_path)

    session.select("SERIAL3")

    saved = session.save()
    assert saved["SERIAL1_PROTOCOL"] == Par(2.0, "saved protocol")
    assert saved["SERIAL2_PROTOCOL"].value == (-1.0 if disable_previous else 1.0)
    assert saved["SERIAL3_PROTOCOL"] == Par(1.0, "Use MAVLink 1")
    assert saved["SERIAL3_BAUD"].value == 57.0
    assert saved["BRD_SER3_RTSCTS"].value == 1.0


def test_rebuild_keeps_both_protocols_after_leaving_a_saved_detour(session: Session, tmp_path: Path) -> None:
    """GIVEN a saved detour with baud and RTS/CTS rows, WHEN rebuilding after a move, THEN both protocols stay put."""
    session.select("None")
    session.reopen(tmp_path)
    session.select("SERIAL2")
    assert session.value("SERIAL2_PROTOCOL") == 2.0

    session.editor.rebuild_current_step_parameters()

    saved = session.save()
    assert saved["SERIAL2_PROTOCOL"] == Par(2.0, "saved protocol")
    assert saved["SERIAL1_PROTOCOL"].value == -1.0
    assert saved["SERIAL2_BAUD"].value == 57.0
    assert saved["BRD_SER2_RTSCTS"].value == 1.0


def test_reopening_two_saved_detours_recovers_the_latest_protocol(session: Session, tmp_path: Path) -> None:
    """GIVEN two saved detours, WHEN reopening and selecting a new port, THEN the latest protocol follows."""
    session.select("None")
    session.reopen(tmp_path)
    session.select("SERIAL2")
    session.reopen(tmp_path)
    session.editor.update_parameter_value("SERIAL2_PROTOCOL", "1")
    session.rows["SERIAL2_PROTOCOL"].set_change_reason("Use MAVLink 1")
    session.select("None")
    session.reopen(tmp_path)

    session.select("SERIAL3")

    saved = session.save()
    assert saved["SERIAL3_PROTOCOL"] == Par(1.0, "Use MAVLink 1")
    assert saved["SERIAL3_BAUD"].value == 57.0
    assert saved["BRD_SER3_RTSCTS"].value == 1.0


def test_reopening_preserves_plain_text_that_mentions_the_detour_marker(session: Session, tmp_path: Path) -> None:
    """GIVEN a reason containing the marker as plain text, WHEN reopening, THEN the full reason remains editable."""
    reason = "Document @serial_detour for maintainers"
    session.rows["SERIAL1_PROTOCOL"].set_change_reason(reason)

    session.reopen(tmp_path)

    assert session.rows["SERIAL1_PROTOCOL"].change_reason == reason


def test_returning_to_an_earlier_disabled_port_from_a_saved_detour(session: Session, tmp_path: Path) -> None:
    """GIVEN a saved detour and an earlier disabled port, WHEN returning, THEN the active protocol moves there."""
    session.select("SERIAL2")
    session.editor.update_parameter_value("SERIAL2_PROTOCOL", "1")
    session.rows["SERIAL2_PROTOCOL"].set_change_reason("Use MAVLink 1")
    session.reopen(tmp_path)
    session.select("None")
    session.reopen(tmp_path)

    assert session.confirm("SERIAL1")
    session.select("SERIAL1")

    saved = session.save()
    assert saved["SERIAL1_PROTOCOL"] == Par(1.0, "Use MAVLink 1")
    assert saved["SERIAL2_PROTOCOL"].value == -1.0


def test_moving_a_saved_port_keeps_independent_serial_settings(session: Session, tmp_path: Path) -> None:
    """GIVEN independent settings on an earlier port, WHEN moving the active port, THEN its own settings follow."""
    session.select("SERIAL2")
    session.fc.fc_parameters.update(SERIAL1_BAUD=9.0, BRD_SER1_RTSCTS=0.0, SERIAL1_OPTIONS=8.0)
    assert session.editor.add_parameter_to_current_file("SERIAL1_BAUD")
    assert session.editor.add_parameter_to_current_file("BRD_SER1_RTSCTS")
    assert session.editor.add_parameter_to_current_file("SERIAL1_OPTIONS")
    session.reopen(tmp_path)

    session.select("SERIAL3")

    saved = session.save()
    assert saved["SERIAL1_BAUD"].value == 9.0
    assert saved["BRD_SER1_RTSCTS"].value == 0.0
    assert saved["SERIAL1_OPTIONS"].value == 8.0
    assert saved["SERIAL3_BAUD"].value == 57.0
    assert saved["BRD_SER3_RTSCTS"].value == 1.0
    assert "SERIAL2_BAUD" not in saved
    assert "BRD_SER2_RTSCTS" not in saved


def test_restored_protocol_follows_a_second_move_before_saving(session: Session, tmp_path: Path) -> None:
    """GIVEN a restored protocol row with no other port settings, WHEN moving again, THEN it follows the port."""
    del session.fs.file_parameters[STEP]["SERIAL1_BAUD"]
    del session.fs.file_parameters[STEP]["BRD_SER1_RTSCTS"]
    session.editor.rebuild_current_step_parameters()
    session.select("None")
    session.reopen(tmp_path)
    session.select("SERIAL2")
    session.editor.rebuild_current_step_parameters()

    session.select("SERIAL3")

    assert session.value("SERIAL3_PROTOCOL") == 2.0
    assert session.value("SERIAL2_PROTOCOL") == -1.0


@pytest.mark.parametrize(
    ("owner", "connection_section", "owner_step", "protocol"),
    [
        ("RC Receiver", "FC Connection", "05_remote_controller_receiver.param", 23.0),
        ("ESC", "FC->ESC Connection", "11_esc_telemetry.param", 16.0),
        ("ESC", "ESC->FC Telemetry", "11_esc_telemetry.param", 16.0),
    ],
)
def test_serial_round_trip_leaves_another_components_protocol_alone(
    session: Session, owner: str, connection_section: str, owner_step: str, protocol: float
) -> None:
    """GIVEN another component owns SERIAL2, WHEN telemetry tries it and returns, THEN telemetry leaves SERIAL2 alone."""
    session.components[owner] = {connection_section: {"Type": "SERIAL2"}}
    session.fs.file_parameters[owner_step] = ParDict({"SERIAL2_PROTOCOL": Par(protocol)})

    session.select("SERIAL2")
    session.ui.ask_yesno.reset_mock()
    session.select("SERIAL1")

    session.ui.ask_yesno.assert_called_once()
    session.ui.show_warning.assert_not_called()
    saved = session.save()
    assert saved["SERIAL2_PROTOCOL"].value == -1.0
    assert saved["SERIAL1_PROTOCOL"].value == 2.0
    assert session.fs.file_parameters[owner_step]["SERIAL2_PROTOCOL"].value == protocol


@pytest.mark.parametrize("disable_previous", [False, True])
def test_returning_to_a_retained_port_carries_a_saved_derived_override(session: Session, disable_previous: bool) -> None:
    """GIVEN a saved manual override on the active protocol, WHEN returning, THEN its value and reason move with it."""
    session.derive_selected_port_protocol()
    session.editor.rebuild_current_step_parameters()
    session.select("SERIAL2")
    session.rows["SERIAL2_PROTOCOL"].set_manual_override(True)
    session.editor.update_parameter_value("SERIAL2_PROTOCOL", "1")
    session.rows["SERIAL2_PROTOCOL"].set_change_reason("Use MAVLink 1")
    session.save()

    session.select("SERIAL1", disable_previous=disable_previous)

    row = session.rows["SERIAL1_PROTOCOL"]
    assert row.is_manual_override
    assert row.get_new_value() == 1.0
    assert row.change_reason == "Use MAVLink 1"
    saved = session.save()
    assert saved["SERIAL1_PROTOCOL"].comment == "@manual_override Use MAVLink 1"
    assert saved["SERIAL2_PROTOCOL"].value == (-1.0 if disable_previous else 1.0)
    if not disable_previous:
        assert saved["SERIAL2_PROTOCOL"].comment == "@manual_override Use MAVLink 1"


def test_returning_to_a_port_respects_its_computed_protocol(session: Session, caplog: pytest.LogCaptureFixture) -> None:
    """
    Use the selected port's computed protocol.

    GIVEN: The two serial ports derive different protocols and the active protocol has no manual override
    WHEN: The user returns to the previous port
    THEN: The returned port uses its own computed value and the rebuild reports no restore failure.
    """
    session.derive_selected_port_protocol(SERIAL1=2.0, SERIAL2=1.0)
    session.editor.rebuild_current_step_parameters()
    session.select("SERIAL2")
    assert session.value("SERIAL2_PROTOCOL") == 1.0
    session.save()
    caplog.clear()

    session.select("SERIAL1")

    assert session.value("SERIAL1_PROTOCOL") == 2.0
    assert not session.rows["SERIAL1_PROTOCOL"].is_manual_override
    assert session.rows["SERIAL1_PROTOCOL"].change_reason == "selected protocol"
    assert not [record for record in caplog.records if record.levelno >= WARNING]


def test_keeping_a_protocol_with_no_reason_preserves_the_blank_comment(session: Session) -> None:
    """
    Keep an uncommented protocol assignment as it was.

    GIVEN: The original port's saved protocol has no change reason
    WHEN: The user selects a different port and keeps the original protocol
    THEN: Saving introduces no comment on the original port.
    """
    session.fs.file_parameters[STEP]["SERIAL1_PROTOCOL"] = Par(2.0)
    session.editor.rebuild_current_step_parameters()

    session.select("SERIAL2", disable_previous=False)

    assert session.save()["SERIAL1_PROTOCOL"] == Par(2.0, "")


def test_removing_an_unsaved_retired_protocol_leaves_a_clean_step(session: Session) -> None:
    """
    Remove the only staged parameter edit.

    GIVEN: A serial port was selected and left again, leaving a newly staged disable in the step
    WHEN: The user deletes the pending disable
    THEN: The protocol is absent and the step no longer has parameter changes to save.
    """
    session.fs.file_parameters[STEP] = ParDict({"OTHER": Par(4.0)})
    session.components["port"] = "None"
    session.derive_selected_port_protocol()
    session.editor.rebuild_current_step_parameters()
    session.select("SERIAL2")
    session.select("None")
    assert session.value("SERIAL2_PROTOCOL") == -1.0
    assert session.editor.has_unsaved_changes()

    session.editor.delete_parameter_from_current_file("SERIAL2_PROTOCOL")

    assert "SERIAL2_PROTOCOL" not in session.editor.get_parameters_as_par_dict()
    assert not session.editor.has_unsaved_changes()


@pytest.mark.parametrize("reselect", [False, True])
def test_rebuild_reports_when_a_protocol_becomes_forced(
    session: Session, caplog: pytest.LogCaptureFixture, reselect: bool
) -> None:
    """
    Surface a serial protocol restore failure.

    GIVEN: The user left a port and a step rule now forces its protocol
    WHEN: The step is rebuilt while that port is retired, or the user selects it again
    THEN: The forced value is preserved and the warning names the port that could not be restored.
    """
    session.select("None")
    session.fs.forced_parameters[STEP] = ParDict({"SERIAL1_PROTOCOL": Par(2.0, "required protocol")})

    if reselect:
        session.select("SERIAL1")
    else:
        session.editor.rebuild_current_step_parameters()

    assert session.value("SERIAL1_PROTOCOL") == 2.0
    assert "Could not restore the serial protocol on SERIAL1_PROTOCOL." in caplog.messages


@pytest.mark.parametrize("disable_previous", [False, True])
@pytest.mark.parametrize("save_intermediate", [False, True])
def test_active_and_retained_protocol_edits_survive_rebuilds(
    session: Session, disable_previous: bool, save_intermediate: bool
) -> None:
    """GIVEN edits to both protocol rows, WHEN the step rebuilds, THEN each port keeps its own edits."""
    session.select("SERIAL2", disable_previous=disable_previous)
    if save_intermediate:
        session.save()
    session.editor.update_parameter_value("SERIAL2_PROTOCOL", "5")
    session.editor.update_parameter_value("SERIAL1_PROTOCOL", "7")
    session.rows["SERIAL1_PROTOCOL"].set_change_reason("Retained port adjustment")

    session.editor.update_vehicle_components({**session.components, "other": "edited"})
    session.editor.rebuild_current_step_parameters()
    session.editor.rebuild_current_step_parameters({"OTHER"})

    assert session.value("SERIAL2_PROTOCOL") == 5.0
    assert session.value("SERIAL1_PROTOCOL") == 7.0
    assert session.rows["SERIAL1_PROTOCOL"].change_reason == "Retained port adjustment"


def test_reverting_a_retained_protocol_to_its_saved_value_survives_rebuilds(session: Session) -> None:
    """GIVEN a changed retained protocol, WHEN reverting to its saved value, THEN the earlier edit stays reverted."""
    session.select("SERIAL2", disable_previous=False)
    session.editor.update_parameter_value("SERIAL1_PROTOCOL", "7")
    session.editor.rebuild_current_step_parameters()

    session.editor.update_parameter_value("SERIAL1_PROTOCOL", "2")
    session.editor.rebuild_current_step_parameters()

    assert session.value("SERIAL1_PROTOCOL") == 2.0


@pytest.mark.parametrize("disable_previous", [False, True])
def test_deleting_a_retained_protocol_keeps_it_out_of_the_step(session: Session, disable_previous: bool) -> None:
    """GIVEN a deleted retained protocol, WHEN rebuilding and saving, THEN the active protocol alone is saved."""
    session.select("SERIAL2", disable_previous=disable_previous)
    session.editor.delete_parameter_from_current_file("SERIAL1_PROTOCOL")

    session.editor.rebuild_current_step_parameters()

    assert "SERIAL1_PROTOCOL" not in session.rows
    assert session.value("SERIAL2_PROTOCOL") == 2.0
    assert "SERIAL1_PROTOCOL" not in session.save()
    session.editor.rebuild_current_step_parameters()
    assert "SERIAL1_PROTOCOL" not in session.rows


def test_a_deleted_renamed_protocol_stays_deleted_across_a_port_round_trip(session: Session) -> None:
    """GIVEN the renamed protocol row was deleted, WHEN the port goes elsewhere and back, THEN it is not restored."""
    session.select("SERIAL2", disable_previous=False)
    session.editor.delete_parameter_from_current_file("SERIAL2_PROTOCOL")

    session.select("SERIAL3", disable_previous=False)
    session.select("SERIAL2", disable_previous=False)

    assert "SERIAL2_PROTOCOL" not in session.rows
    assert "SERIAL2_PROTOCOL" not in session.save()


def test_a_deleted_derived_row_is_not_resurrected_by_rebuilds_or_selection_changes(session: Session) -> None:
    """GIVEN a derived protocol row the user deleted, WHEN rebuilt or reselected, THEN it only returns by manual re-add."""
    session.fs.file_parameters[STEP] = ParDict({"OTHER": Par(4.0)})
    session.components["port"] = "None"
    session.derive_selected_port_protocol()
    session.fc.fc_parameters = {"SERIAL2_PROTOCOL": 0.0, "SERIAL3_PROTOCOL": 0.0}
    session.editor.rebuild_current_step_parameters()

    session.select("SERIAL2")
    assert "SERIAL2_PROTOCOL" in session.rows
    session.editor.delete_parameter_from_current_file("SERIAL2_PROTOCOL")

    session.editor.rebuild_current_step_parameters()
    assert "SERIAL2_PROTOCOL" not in session.rows
    session.select("SERIAL3")
    session.select("SERIAL2")
    assert "SERIAL2_PROTOCOL" not in session.rows

    assert "SERIAL2_PROTOCOL" not in session.save()
    assert not session.editor._has_unsaved_changes()

    assert session.editor.add_parameter_to_current_file("SERIAL2_PROTOCOL")
    session.editor.rebuild_current_step_parameters()
    assert "SERIAL2_PROTOCOL" in session.rows


def test_retained_upload_choice_survives_deselection(session: Session) -> None:
    """GIVEN different choices on two ports, WHEN disconnecting, THEN the old port stays excluded."""
    session.select("SERIAL2")
    selection = session.editor.upload_selection
    selection.set("SERIAL1_PROTOCOL", selected=False)
    selection.set("SERIAL2_PROTOCOL", selected=True)

    session.select("None")

    assert session.value("SERIAL1_PROTOCOL") == -1
    assert "SERIAL1_PROTOCOL" not in selection.selected_names(session.rows, fc_connected=True)
