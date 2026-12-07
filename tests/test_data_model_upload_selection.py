#!/usr/bin/env python3

"""
Tests for the Tk-free upload selection model.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

from ardupilot_methodic_configurator.data_model_ardupilot_parameter import ArduPilotParameter
from ardupilot_methodic_configurator.data_model_par_dict import Par
from ardupilot_methodic_configurator.data_model_upload_selection import UploadSelection


def test_project_parameter_defaults_to_selected_when_fc_is_connected() -> None:
    """Given a project step parameter, when the FC is connected, then it is selected by default."""
    selection = UploadSelection()
    param = ArduPilotParameter("ROLL_P", Par(0.2), fc_value=0.2)

    assert selection.get("ROLL_P", param, fc_connected=True) is True


def test_nothing_is_selected_without_fc_connection() -> None:
    """Given any parameter, when no FC is connected, then it is never selected."""
    selection = UploadSelection()
    selection.set("ROLL_P", selected=True)
    param = ArduPilotParameter("ROLL_P", Par(0.2), fc_value=0.1)

    assert selection.get("ROLL_P", param, fc_connected=False) is False


def test_external_parameter_defaults_to_selected_only_when_different_from_fc() -> None:
    """Given external file rows, when the FC is connected, then only changed or unknown-on-FC rows are selected."""
    selection = UploadSelection()
    changed = ArduPilotParameter("CHANGED", Par(0.2), fc_value=0.1)
    unchanged = ArduPilotParameter("UNCHANGED", Par(0.1), fc_value=0.1)
    missing = ArduPilotParameter("MISSING", Par(0.1))

    assert selection.get("CHANGED", changed, fc_connected=True, external=True) is True
    assert selection.get("UNCHANGED", unchanged, fc_connected=True, external=True) is False
    assert selection.get("MISSING", missing, fc_connected=True, external=True) is True


def test_readonly_external_parameter_cannot_be_selected() -> None:
    """Given a readonly external row that differs from the FC, when the user selects it, then it stays unselected."""
    selection = UploadSelection()
    readonly = ArduPilotParameter("READONLY", Par(0.2), metadata={"ReadOnly": True}, fc_value=0.1)
    selection.set("READONLY", selected=True)

    assert selection.is_selectable(readonly, fc_connected=True, external=True) is False
    assert selection.get("READONLY", readonly, fc_connected=True, external=True) is False


def test_readonly_project_parameter_keeps_its_upload_selection() -> None:
    """Given a readonly parameter in a project step, when the FC is connected, then it stays selectable as before."""
    selection = UploadSelection()
    readonly = ArduPilotParameter("READONLY", Par(0.2), metadata={"ReadOnly": True}, fc_value=0.2)

    assert selection.is_selectable(readonly, fc_connected=True) is True
    assert selection.get("READONLY", readonly, fc_connected=True) is True


def test_explicit_choice_overrides_the_default() -> None:
    """Given a default-selected parameter, when the user clears it, then the explicit choice is kept."""
    selection = UploadSelection()
    param = ArduPilotParameter("ROLL_P", Par(0.2), fc_value=0.2)
    selection.set("ROLL_P", selected=False)

    assert selection.get("ROLL_P", param, fc_connected=True) is False


def test_bulk_toggle_applies_to_rows_not_yet_rendered() -> None:
    """Given a bulk clear, when rows are later rendered after a filter change, then they inherit the bulk choice."""
    selection = UploadSelection()
    selection.set_all(["VISIBLE"], selected=False)
    later_row = ArduPilotParameter("LATER", Par(0.2), fc_value=0.1)

    assert selection.get("LATER", later_row, fc_connected=True, external=True) is False


def test_selected_names_lists_only_selected_parameters() -> None:
    """Given a mix of selected and cleared parameters, when asked for the selection, then only selected names are returned."""
    selection = UploadSelection()
    params = {
        "ROLL_P": ArduPilotParameter("ROLL_P", Par(0.2), fc_value=0.2),
        "PITCH_P": ArduPilotParameter("PITCH_P", Par(0.2), fc_value=0.2),
    }
    selection.set("PITCH_P", selected=False)

    assert selection.selected_names(params, fc_connected=True) == ["ROLL_P"]


def test_forgotten_parameter_falls_back_to_default() -> None:
    """Given a deleted parameter with a cleared choice, when it is recreated, then the default rule applies again."""
    selection = UploadSelection()
    param = ArduPilotParameter("ROLL_P", Par(0.2), fc_value=0.2)
    selection.set("ROLL_P", selected=False)

    selection.forget("ROLL_P")

    assert selection.get("ROLL_P", param, fc_connected=True) is True


def test_reset_clears_choices_and_bulk_state() -> None:
    """Given a bulk toggle and individual choices, when the step is reset, then the defaults are restored."""
    selection = UploadSelection()
    param = ArduPilotParameter("ROLL_P", Par(0.2), fc_value=0.2)
    selection.set_all(["ROLL_P"], selected=False)

    selection.reset()

    assert selection.get("ROLL_P", param, fc_connected=True) is True
