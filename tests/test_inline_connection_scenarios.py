#!/usr/bin/env python3

"""
Serial-port detour and deleted-derived-row scenarios for the inline component editor.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2026 Amilcar Lucas

SPDX-License-Identifier: GPL-3.0-or-later
"""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from ardupilot_methodic_configurator.data_model_par_dict import Par, ParDict
from ardupilot_methodic_configurator.data_model_parameter_editor import ParameterEditor
from ardupilot_methodic_configurator.frontend_tkinter_parameter_editor import ParameterEditorWindow

# pylint: disable=protected-access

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
        self.components = {"port": "SERIAL1", "other": "initial"}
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
        self.window = SimpleNamespace(parameter_editor=self.editor, ui=self.ui)

    @property
    def rows(self) -> dict:
        return self.editor.current_step_parameters

    def value(self, name: str) -> float:
        return self.rows[name].get_new_value()

    def select(self, port: str, *, disable_previous: bool = True) -> None:
        """Mimic ParameterEditorWindow._sync_inline_component_changes for a new port selection."""
        proposed = {**self.components, "port": port}
        change = self.editor.get_connection_change(proposed)
        self.ui.ask_yesno.return_value = disable_previous
        old_serial = ParameterEditorWindow._snapshot_old_serial_protocol(self.window, change)
        self.editor.update_vehicle_components(proposed)
        self.editor.rebuild_current_step_parameters()
        ParameterEditorWindow._restore_old_serial_protocol(self.window, old_serial)

    def save(self) -> ParDict:
        self.editor._export_current_file(annotate_doc=False)
        return self.fs.file_parameters[STEP]

    def derive_selected_port_protocol(self) -> None:
        """Make the step derive SERIAL<n>_PROTOCOL=2 for the selected serial port."""
        self.fs.configuration_steps[STEP]["derived_parameters"] = {}

        def compute(*_args: object) -> tuple[str, str]:
            port = self.components["port"]
            self.fs.derived_parameters[STEP] = (
                ParDict({f"{port}_PROTOCOL": Par(2.0, "selected protocol")}) if port.startswith("SERIAL") else ParDict()
            )
            return "", ""

        self.fs.compute_forced_and_derived_parameters.side_effect = compute


@pytest.fixture(name="session")
def session_fixture() -> Session:
    return Session()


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

    session.select("SERIAL2")
    session.select("None")
    if save_intermediate:
        session.save()
    session.select("SERIAL3")
    saved = session.save()

    assert saved["SERIAL2_PROTOCOL"].value == -1.0
    assert saved["SERIAL3_PROTOCOL"].value == 2.0
    assert saved["SERIAL3_BAUD"].value == 115.0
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


def test_keeping_the_old_protocol_leaves_the_file_clean(session: Session) -> None:
    """GIVEN the user declines disabling the old port, WHEN returning to it, THEN nothing is unsaved."""
    session.select("None", disable_previous=False)
    session.select("SERIAL1")

    assert not session.editor._has_unsaved_changes()


def test_a_detour_reports_an_occupied_destination_but_allows_the_return(session: Session) -> None:
    """GIVEN SERIAL2 already configured, WHEN moving SERIAL1 there, THEN conflicts are listed; returning is allowed."""
    session.fs.file_parameters[STEP]["SERIAL2_BAUD"] = Par(9.0, "independent")
    session.editor.rebuild_current_step_parameters()

    assert ("SERIAL1_BAUD", "SERIAL2_BAUD") in session.editor.connection_change_conflicts("SERIAL1", "SERIAL2")

    session.select("None")
    assert session.editor.connection_change_conflicts("SERIAL1", "SERIAL1") == []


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
