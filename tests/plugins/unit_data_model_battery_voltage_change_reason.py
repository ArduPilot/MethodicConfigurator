#!/usr/bin/env python3

"""
Unit tests for staging a voltage calibration in the parameter table and for its change reason.

The flight controller and parameter editor are built like those of the calibration guard tests.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2026 Allister779

SPDX-License-Identifier: GPL-3.0-or-later
"""

from collections.abc import Iterator
from unittest.mock import patch

import pytest

from ardupilot_methodic_configurator.data_model_ardupilot_parameter import ArduPilotParameter
from ardupilot_methodic_configurator.data_model_par_dict import Par
from ardupilot_methodic_configurator.internationalization import translations_in_every_language
from ardupilot_methodic_configurator.plugins.data_model_battery_monitor import (
    BatteryMonitorDataModel,
    VoltageCalibrationProposal,
)
from tests.plugins.unit_data_model_battery_voltage_calibration import (
    MODEL_MODULE,
    make_flight_controller,
    make_parameter_editor,
    settling_clock,
)

# pylint: disable=redefined-outer-name


@pytest.fixture(autouse=True)
def readings_settle_between_checks() -> Iterator[None]:
    """Let the post-upload wait for a fresh reading pass between any two checks."""
    with settling_clock():
        yield


@pytest.fixture
def model() -> BatteryMonitorDataModel:
    """A battery monitor model able to calibrate battery 1, as in the calibration guard tests."""
    return BatteryMonitorDataModel(make_flight_controller(), make_parameter_editor())


class TestApplyingVoltageCalibration:
    """Applying stages the value in the parameter table only."""

    def test_new_multiplier_is_staged_in_table_with_reason_and_not_uploaded(self, model: BatteryMonitorDataModel) -> None:
        """
        New multiplier is staged in table with reason and not uploaded.

        GIVEN: A proposal of 10.1 -> 10.3525
        WHEN: The user applies it
        THEN: The table's new value and change reason are set, and nothing is sent to the FC.
        """
        proposal = model.propose_voltage_multiplier(0, 12.3)

        assert model.apply_voltage_calibration(proposal) is True

        parameter = model.parameter_editor.current_step_parameters["BATT_VOLT_MULT"]  # type: ignore[union-attr]
        assert parameter.get_new_value() == pytest.approx(10.3525)
        assert (
            parameter.change_reason
            == "Calibrated: multimeter 12.3 V, flight controller reported 12 V with 10.1 as multiplier."
        )
        model.flight_controller.set_param.assert_not_called()  # type: ignore[attr-defined]

    def test_note_typed_before_calibrating_keeps_only_the_latest_calibration(self, model: BatteryMonitorDataModel) -> None:
        """
        Recalibrating replaces the generated text but keeps the user's own notes, wherever they are.

        GIVEN: The user typed a note, calibrated, then added another note after the generated text
        WHEN: The user calibrates again before saving
        THEN: Both notes are kept and only the latest calibration details remain
        """
        parameter = model.parameter_editor.current_step_parameters["BATT_VOLT_MULT"]  # type: ignore[union-attr]
        parameter.set_change_reason("Power module replaced")
        model.apply_voltage_calibration(model.propose_voltage_multiplier(0, 12.3))
        parameter.set_change_reason(parameter.change_reason + "; checked twice")

        assert model.apply_voltage_calibration(model.propose_voltage_multiplier(0, 12.4)) is True

        assert parameter.change_reason == (
            "Power module replaced; checked twice; Calibrated: multimeter 12.4 V, "
            "flight controller reported 12 V with 10.1 as multiplier."
        )

    def test_note_appended_without_separator_is_kept(self, model: BatteryMonitorDataModel) -> None:
        """
        Only the generated calibration text is replaced, not the rest of its field.

        GIVEN: The user added " (Fluke 87)" right after the generated text of a calibration
        WHEN: The user calibrates again before saving
        THEN: The note is kept in front of the new calibration details
        """
        parameter = model.parameter_editor.current_step_parameters["BATT_VOLT_MULT"]  # type: ignore[union-attr]
        model.apply_voltage_calibration(model.propose_voltage_multiplier(0, 12.3))
        parameter.set_change_reason(parameter.change_reason + " (Fluke 87)")

        assert model.apply_voltage_calibration(model.propose_voltage_multiplier(0, 12.4)) is True

        assert parameter.change_reason == (
            "(Fluke 87); Calibrated: multimeter 12.4 V, flight controller reported 12 V with 10.1 as multiplier."
        )

    def test_note_typed_against_the_old_value_is_kept_whole(self, model: BatteryMonitorDataModel) -> None:
        """
        The generated numbers are matched exactly, so a note typed right after them keeps its first letter.

        GIVEN: The user typed "Extra check" straight after the generated old value, with no space
        WHEN: The user calibrates again before saving
        THEN: "Extra check" is kept whole in front of the new calibration details
        """
        parameter = model.parameter_editor.current_step_parameters["BATT_VOLT_MULT"]  # type: ignore[union-attr]
        model.apply_voltage_calibration(model.propose_voltage_multiplier(0, 12.3))
        parameter.set_change_reason(parameter.change_reason + "Extra check")

        assert model.apply_voltage_calibration(model.propose_voltage_multiplier(0, 12.4)) is True

        assert parameter.change_reason.startswith("Extra check; Calibrated: multimeter 12.4 V")

    def test_note_starting_with_digits_typed_against_the_old_value_is_kept_whole(self, model: BatteryMonitorDataModel) -> None:
        """
        Exactly the text generated last time is replaced, so digits typed right after it stay with the note.

        GIVEN: The user typed "2nd pass" straight after the generated old value, with no space
        WHEN: The user calibrates again before saving
        THEN: "2nd pass" is kept whole in front of the new calibration details
        """
        parameter = model.parameter_editor.current_step_parameters["BATT_VOLT_MULT"]  # type: ignore[union-attr]
        model.apply_voltage_calibration(model.propose_voltage_multiplier(0, 12.3))
        parameter.set_change_reason(parameter.change_reason + "2nd pass")

        assert model.apply_voltage_calibration(model.propose_voltage_multiplier(0, 12.4)) is True

        assert parameter.change_reason.startswith("2nd pass; Calibrated: multimeter 12.4 V")

    @pytest.mark.parametrize("saved_with_note", [False, True])
    @pytest.mark.parametrize(("saved_old", "note"), [("10.1", "2nd pass"), ("10", "2.5 V reference")])
    def test_note_typed_against_a_saved_calibration_is_kept_whole(
        self, model: BatteryMonitorDataModel, saved_with_note: bool, saved_old: str, note: str
    ) -> None:
        """
        The saved generated text ends with words, so digits typed straight after it are not read as part of a number.

        GIVEN: The file's change reason is a calibration, maybe with a whole-number old multiplier, and a note that
               may start with a decimal number follows it with no space, saved or not
        WHEN: The user calibrates
        THEN: The note is kept whole in front of the new calibration details
        """
        saved = f"Calibrated: multimeter 12.3 V, flight controller reported 12 V with {saved_old} as multiplier."
        on_file = saved + note if saved_with_note else saved
        parameter = ArduPilotParameter("BATT_VOLT_MULT", Par(10.1, on_file), metadata={}, fc_value=10.1)
        model.parameter_editor.current_step_parameters["BATT_VOLT_MULT"] = parameter  # type: ignore[union-attr]
        if not saved_with_note:
            parameter.set_change_reason(saved + note)

        assert model.apply_voltage_calibration(model.propose_voltage_multiplier(0, 12.4)) is True

        assert parameter.change_reason.startswith(f"{note}; Calibrated: multimeter 12.4 V")

    def test_note_saved_with_an_earlier_calibration_is_kept(self, model: BatteryMonitorDataModel) -> None:
        """
        A saved reason is no longer an unsaved edit, but its notes must survive a new calibration.

        GIVEN: The file's change reason is "Fluke 87" followed by an earlier calibration, and it is not edited
        WHEN: The user calibrates again
        THEN: "Fluke 87" is kept and only the latest calibration details follow it
        """
        saved = "Fluke 87; Calibrated: multimeter 12.3 V, flight controller reported 12 V with 10.1 as multiplier."
        parameter = ArduPilotParameter("BATT_VOLT_MULT", Par(10.1, saved), metadata={}, fc_value=10.1)
        model.parameter_editor.current_step_parameters["BATT_VOLT_MULT"] = parameter  # type: ignore[union-attr]

        assert model.apply_voltage_calibration(model.propose_voltage_multiplier(0, 12.4)) is True

        assert parameter.change_reason.startswith("Fluke 87; Calibrated: multimeter 12.4 V")
        assert parameter.change_reason.count("Calibrated:") == 1

    @pytest.mark.parametrize(
        ("saved_prefix", "ui_language", "new_prefix", "later_details"),
        [
            ("Calibrated:", {"Calibrated:": "Kalibriert:"}, "Kalibriert:", ()),
            ("Kalibriert:", {}, "Calibrated:", ()),
            (
                "Kalibriert:",
                {},
                "Calibrated:",
                ("Multimeter {measured} V, Flugsteuerung meldete {reported} V mit Multiplikator {old} eingestellt.",),
            ),
        ],
        ids=["saved_in_english", "saved_in_german", "saved_in_german_before_details_were_translated"],
    )
    def test_calibration_saved_in_one_language_is_recognised_in_another(
        self,
        model: BatteryMonitorDataModel,
        saved_prefix: str,
        ui_language: dict[str, str],
        new_prefix: str,
        later_details: tuple[str, ...],
    ) -> None:
        """
        A project saved with one UI language keeps its notes when recalibrated in another.

        GIVEN: A saved "Fluke 87" note and calibration in one language, maybe before the details text was translated
        WHEN: The calibration is applied with the UI in another language
        THEN: "Fluke 87" is kept, the saved calibration is removed and the new one follows the note
        """
        saved = f"Fluke 87; {saved_prefix} multimeter 12.3 V, flight controller reported 12 V with 10.1 as multiplier."
        parameter = ArduPilotParameter("BATT_VOLT_MULT", Par(10.1, saved), metadata={}, fc_value=10.1)
        model.parameter_editor.current_step_parameters["BATT_VOLT_MULT"] = parameter  # type: ignore[union-attr]
        proposal = model.propose_voltage_multiplier(0, 12.4)

        def shipped(msgid: str) -> tuple[str, ...]:
            return translations_in_every_language(msgid) + (later_details if msgid.startswith("multimeter") else ())

        with (
            patch(f"{MODEL_MODULE}._", side_effect=lambda text: ui_language.get(text, text)),
            patch(f"{MODEL_MODULE}.translations_in_every_language", side_effect=shipped),
        ):
            assert model.apply_voltage_calibration(proposal) is True

        assert parameter.change_reason.startswith(f"Fluke 87; {new_prefix} multimeter 12.4 V")
        assert parameter.change_reason.count(":") == 1

    def test_unsaved_typed_reason_is_kept(self, model: BatteryMonitorDataModel) -> None:
        """
        A change reason the user typed but has not saved is not lost.

        GIVEN: The user edited BATT_VOLT_MULT's change reason without changing its value
        WHEN: The calibration is applied
        THEN: The typed reason is kept, followed by the calibration details
        """
        parameter = model.parameter_editor.current_step_parameters["BATT_VOLT_MULT"]  # type: ignore[union-attr]
        parameter.set_change_reason("Power module replaced")

        assert model.apply_voltage_calibration(model.propose_voltage_multiplier(0, 12.3)) is True

        assert parameter.change_reason.startswith("Power module replaced; Calibrated: multimeter 12.3 V")

    def test_repeated_calibration_replaces_the_earlier_calibration_reason(self, model: BatteryMonitorDataModel) -> None:
        """
        Calibrating twice before saving keeps only the latest calibration details.

        GIVEN: A calibration was already applied but not saved
        WHEN: The user calibrates again with another reading
        THEN: The change reason describes only the new reading
        """
        parameter = model.parameter_editor.current_step_parameters["BATT_VOLT_MULT"]  # type: ignore[union-attr]
        model.apply_voltage_calibration(model.propose_voltage_multiplier(0, 12.3))

        assert model.apply_voltage_calibration(model.propose_voltage_multiplier(0, 12.4)) is True

        assert (
            parameter.change_reason
            == "Calibrated: multimeter 12.4 V, flight controller reported 12 V with 10.1 as multiplier."
        )

    def test_table_value_text_shows_what_the_table_holds(self, model: BatteryMonitorDataModel) -> None:
        """
        The table's value is reported for messages, and an empty string for a row that is not there.

        GIVEN: BATT_VOLT_MULT is in the table, BATT2_VOLT_MULT is not
        WHEN: Their table values are requested
        THEN: The first gives its value and the second an empty string
        """
        assert model.get_table_value_text("BATT_VOLT_MULT") == "10.1"
        assert model.get_table_value_text("BATT2_VOLT_MULT") == ""

    def test_out_of_range_value_is_staged_after_confirmation(self, model: BatteryMonitorDataModel) -> None:
        """
        Out of range value is staged after confirmation.

        GIVEN: A confirmed proposal outside the documented range
        WHEN: The user applies it
        THEN: The value is staged anyway.
        """
        model.parameter_editor.current_step_parameters["BATT_VOLT_MULT"] = ArduPilotParameter(  # type: ignore[union-attr]
            "BATT_VOLT_MULT", Par(10.1), metadata={"min": 10.0, "max": 10.5}, fc_value=10.1
        )
        proposal = model.propose_voltage_multiplier(0, 12.6)
        assert model.apply_voltage_calibration(proposal) is True
        assert model.parameter_editor.current_step_parameters["BATT_VOLT_MULT"].get_new_value() == pytest.approx(10.605)  # type: ignore[union-attr]

    def test_unchanged_value_is_reported(self, model: BatteryMonitorDataModel) -> None:
        """
        Unchanged value is reported.

        GIVEN: The multimeter agrees with the FC
        WHEN: The user applies the proposal
        THEN: False is returned because the value does not change.
        """
        assert model.apply_voltage_calibration(model.propose_voltage_multiplier(0, 12.0)) is False

    def test_apply_refuses_when_parameter_left_the_table(self, model: BatteryMonitorDataModel) -> None:
        """
        Apply refuses when parameter left the table.

        GIVEN: The table changed after the proposal was made
        WHEN: The user applies it
        THEN: A ValueError is raised.
        """
        proposal = VoltageCalibrationProposal(0, "BATT_VOLT_MULT", 12.3, 12.0, 10.1, 10.3525)
        model.parameter_editor.current_step_parameters.clear()  # type: ignore[union-attr]
        with pytest.raises(ValueError, match="not in this step"):
            model.apply_voltage_calibration(proposal)
