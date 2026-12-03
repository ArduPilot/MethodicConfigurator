#!/usr/bin/env python3

"""
Serial-port detour and deleted-derived-row scenarios for the inline component editor.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2026 Amilcar Lucas

SPDX-License-Identifier: GPL-3.0-or-later
"""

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

    def select(self, port: str, *, disable_previous: bool = True) -> None:
        """Apply a port selection with the requested previous-port setting."""
        proposed = {**self.components, "port": port}
        change = self.editor.preview_connection_change(proposed)
        self.ui.ask_yesno.return_value = disable_previous
        old_serial = ParameterEditorWindow._confirm_old_serial_protocol(self.window, change)
        self.editor.update_vehicle_components(proposed)
        self.editor.rebuild_current_step_parameters()
        ParameterEditorWindow._restore_old_serial_protocol(self.window, old_serial)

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


def test_gnss_cannot_take_a_serial_port_used_by_the_rc_receiver(session: Session) -> None:
    """
    Protect the RC receiver's serial protocol.

    GIVEN: A GNSS step with no port selected and an RC receiver using SERIAL2
    WHEN: The user selects SERIAL2 for a direct GNSS receiver
    THEN: The editor warns about the receiver and blocks the selection before staging GPS mode.
    """
    session.components["port"] = "None"
    session.components["RC Receiver"] = {"FC Connection": {"Type": "SERIAL2", "Protocol": "CRSF"}}
    session.fs.get_component.return_value = "GNSS Receiver"
    session.fs.file_parameters[STEP] = ParDict({"OTHER": Par(4.0)})
    session.derive_selected_port_protocol(SERIAL2=5.0)
    session.load_step()

    assert not session.confirm("SERIAL2")
    session.ui.ask_yesno.assert_not_called()
    assert "RC Receiver" in session.ui.show_warning.call_args.args[1]
    assert "SERIAL2_PROTOCOL" not in session.rows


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
def test_telemetry_cannot_stage_a_protocol_on_the_rc_receiver_port(session: Session, protocol_source: str) -> None:
    """
    Protect the RC receiver's protocol from a telemetry move.

    GIVEN: The RC receiver uses SERIAL2 and the telemetry step would stage a protocol there
    WHEN: The user tries to move telemetry from SERIAL1 to SERIAL2
    THEN: The editor warns about the receiver and blocks the move.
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

    assert not session.confirm("SERIAL2")

    session.ui.ask_yesno.assert_not_called()
    assert "RC Receiver" in session.ui.show_warning.call_args.args[1]
    assert "SERIAL2_PROTOCOL" not in session.rows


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
