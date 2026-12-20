#!/usr/bin/env python3

"""
GUI tests for the battery monitor plugin's voltage calibration controls.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2026 Allister779

SPDX-License-Identifier: GPL-3.0-or-later
"""

import tkinter as tk
from collections.abc import Generator, Iterator
from itertools import count
from tkinter import ttk
from typing import cast
from unittest.mock import MagicMock, patch

import pytest

from ardupilot_methodic_configurator.backend_flightcontroller import FlightController
from ardupilot_methodic_configurator.data_model_ardupilot_parameter import ArduPilotParameter
from ardupilot_methodic_configurator.data_model_par_dict import Par
from ardupilot_methodic_configurator.plugins.data_model_battery_monitor import BatteryMonitorDataModel
from ardupilot_methodic_configurator.plugins.frontend_tkinter_battery_monitor import BatteryMonitorView

MODEL_MODULE = "ardupilot_methodic_configurator.plugins.data_model_battery_monitor"

pytestmark = pytest.mark.usefixtures("cleanup_battery_monitor_views")

# pylint: disable=redefined-outer-name,protected-access

GUI_MODULE = "ardupilot_methodic_configurator.plugins.frontend_tkinter_battery_monitor"


@pytest.fixture(autouse=True)
def readings_settle_between_checks() -> Iterator[None]:
    """
    Let the post-upload wait for a fresh reading pass between any two checks.

    Every check records the voltage parameters and the first one starts the wait; tests that need the wait
    patch time_monotonic themselves.
    """
    clock = count(start=1000.0, step=10.0)
    with patch(f"{MODEL_MODULE}.time_monotonic", side_effect=lambda: next(clock)):
        yield


@pytest.fixture
def flight_controller() -> MagicMock:
    """A connected FC with two analog monitors; battery 1 reports 12.00 V with BATT_VOLT_MULT 10.1."""
    fc = MagicMock(spec=FlightController)
    fc.master = MagicMock()
    fc.fc_parameters = {
        "BATT_MONITOR": 4,
        "BATT_VOLT_MULT": 10.1,
        "BATT_OPTIONS": 0,
        "BATT2_MONITOR": 3,
        "BATT2_VOLT_MULT": 11.0,
        "BATT2_OPTIONS": 0,
    }
    fc.is_battery_monitoring_enabled.return_value = True
    fc.request_periodic_battery_status.return_value = (True, "")
    fc.get_battery_statuses.return_value = ({0: (12.0, 1.5), 1: (8.0, float("nan"))}, "")
    fc.get_voltage_thresholds.return_value = (11.0, 16.8)
    fc.fetch_param.side_effect = lambda name, timeout=5: fc.fc_parameters.get(name)  # noqa: ARG005
    return fc


@pytest.fixture
def parameter_editor() -> MagicMock:
    """A parameter editor whose current step holds both multipliers."""
    editor = MagicMock()
    editor.current_step_parameters = {
        name: ArduPilotParameter(name, Par(value), metadata={}, fc_value=value)
        for name, value in (("BATT_VOLT_MULT", 10.1), ("BATT2_VOLT_MULT", 11.0))
    }
    return editor


@pytest.fixture
def view(
    tk_root: tk.Tk, flight_controller: MagicMock, parameter_editor: MagicMock
) -> Generator[BatteryMonitorView, None, None]:
    """A battery monitor view whose host window has a parameter table."""
    base_window = MagicMock()
    base_window.root = tk_root
    base_window.show_only_differences.get.return_value = False
    base_window.gui_complexity = "normal"
    battery_view = BatteryMonitorView(
        cast("ttk.Frame", tk_root), BatteryMonitorDataModel(flight_controller, parameter_editor), base_window
    )
    battery_view._update_battery_status()
    yield battery_view
    battery_view.destroy()


class TestCalibrationControls:
    """The calibration controls follow the battery configuration."""

    def test_user_can_choose_each_enabled_battery(self, view: BatteryMonitorView) -> None:
        """
        User can choose each enabled battery.

        GIVEN: Two enabled battery monitors
        WHEN: The plugin shows the calibration controls
        THEN: Both batteries can be selected and the button is enabled.
        """
        assert tuple(view.calibration_battery_combobox["values"]) == ("Battery 1", "Battery 2")
        assert view.calibration_battery.get() == "Battery 1"
        assert str(view.calibrate_button.cget("state")) == "normal"
        assert view.calibration_status.get() == ""

    def test_digital_monitor_disables_calibration_and_explains_why(
        self, view: BatteryMonitorView, flight_controller: MagicMock
    ) -> None:
        """
        Digital monitor disables calibration and explains why.

        GIVEN: Battery 1 is changed to a DroneCAN monitor
        WHEN: The display refreshes
        THEN: The button and entry are disabled and the reason is shown.
        """
        flight_controller.fc_parameters["BATT_MONITOR"] = 8
        view._update_battery_status()

        assert str(view.calibrate_button.cget("state")) == "disabled"
        assert str(view.measured_voltage_entry.cget("state")) == "disabled"
        assert "BATT_MONITOR is 8" in view.calibration_status.get()

    def test_selection_survives_refresh_and_battery_removal(
        self, view: BatteryMonitorView, flight_controller: MagicMock
    ) -> None:
        """
        Selection survives refresh and battery removal.

        GIVEN: Battery 2 is selected
        WHEN: The display refreshes, then battery 2 is disabled
        THEN: The selection stays on battery 2, then falls back to battery 1.
        """
        view.calibration_battery_combobox.current(1)
        view._update_battery_status()
        assert view._selected_calibration_battery_id() == 1

        flight_controller.fc_parameters["BATT2_MONITOR"] = 0
        view._update_battery_status()
        assert tuple(view.calibration_battery_combobox["values"]) == ("Battery 1",)
        assert view._selected_calibration_battery_id() == 0

    def test_empty_selection_does_not_crash_on_tk_9(self, view: BatteryMonitorView) -> None:
        """
        Tk 9 raises TclError from Combobox.current() when nothing is selected.

        GIVEN: The battery selector is empty and current() behaves as on Tk 9
        WHEN: The calibration controls refresh
        THEN: Battery 1 is selected without calling current() to read the selection
        """
        combobox = view.calibration_battery_combobox
        set_current = combobox.current

        def tk9_current(newindex: int | None = None) -> object:
            if newindex is None:
                message = 'expected integer but got ""'
                raise tk.TclError(message)
            return set_current(newindex)

        view.calibration_battery.set("")
        with patch.object(combobox, "current", side_effect=tk9_current):
            view._refresh_calibration_controls()

        assert view.calibration_battery.get() == "Battery 1"
        assert view._selected_calibration_battery_id() == 0

    def test_measured_voltage_is_cleared_when_the_battery_changes(
        self, view: BatteryMonitorView, flight_controller: MagicMock
    ) -> None:
        """
        A multimeter reading belongs to the battery it was measured on.

        GIVEN: The user entered a voltage for battery 2
        WHEN: The display refreshes, then battery 2 is disabled and the selection falls back to battery 1
        THEN: The voltage stays through the refresh and is cleared on the fallback
        """
        view.calibration_battery_combobox.current(1)
        view._refresh_calibration_controls()
        view.measured_voltage.set("8.4")
        view._update_battery_status()
        assert view.measured_voltage.get() == "8.4"

        flight_controller.fc_parameters["BATT2_MONITOR"] = 0
        view._update_battery_status()
        assert view.measured_voltage.get() == ""

    def test_calibration_is_disabled_while_the_plugin_is_paused(self, view: BatteryMonitorView) -> None:
        """
        A paused plugin must not read the link another tool owns.

        GIVEN: The plugin is paused for the FC file browser
        WHEN: The user presses Return in the voltage entry
        THEN: The controls are disabled, nothing happens, and resuming enables them again
        """
        view.on_deactivate()
        assert str(view.calibrate_button.cget("state")) == "disabled"
        assert str(view.measured_voltage_entry.cget("state")) == "disabled"
        assert "paused" in view.calibration_status.get()

        view.measured_voltage.set("12.3")
        with patch(f"{GUI_MODULE}.showerror") as error, patch(f"{GUI_MODULE}.askyesno") as ask:
            view._on_calibrate_voltage()
        error.assert_not_called()
        ask.assert_not_called()

        view.on_activate()  # the fixture's destroy() cancels the timer this starts
        assert str(view.calibrate_button.cget("state")) == "normal"

    def test_every_calibration_control_has_a_tooltip(
        self, tk_root: tk.Tk, flight_controller: MagicMock, parameter_editor: MagicMock
    ) -> None:
        """
        Every calibration control explains itself on hover.

        GIVEN: The battery monitor view is created
        WHEN: Its calibration controls are set up
        THEN: The battery selector, the measured-voltage entry, their labels and the calculate button each get a tooltip.
        """
        with patch(f"{GUI_MODULE}.show_tooltip") as tooltip:
            battery_view = BatteryMonitorView(
                cast("ttk.Frame", tk_root), BatteryMonitorDataModel(flight_controller, parameter_editor), MagicMock()
            )
        try:
            widgets_with_tooltips = {call.args[0] for call in tooltip.call_args_list}
            assert battery_view.calibration_battery_combobox in widgets_with_tooltips
            assert battery_view.measured_voltage_entry in widgets_with_tooltips
            assert battery_view.calibrate_button in widgets_with_tooltips
            labels = {widget.cget("text") for widget in widgets_with_tooltips if isinstance(widget, ttk.Label)}
            assert labels == {"Battery:", "Measured voltage (V):"}
        finally:
            battery_view.destroy()


class TestCalibrationWorkflow:
    """The user enters a multimeter reading, confirms the before -> after value and it is staged."""

    def test_user_confirms_and_new_multiplier_is_staged_in_table(
        self, view: BatteryMonitorView, parameter_editor: MagicMock
    ) -> None:
        """
        User confirms and new multiplier is staged in table.

        GIVEN: The FC reports 12.00 V for battery 1
        WHEN: The user enters 12.3 V and confirms
        THEN: The dialog showed 10.1 -> 10.3525, the table holds 10.3525 and the table is refreshed without
              skipping the step, which may have no row left differing from the FC.
        """
        view.measured_voltage.set("12.3")
        with patch(f"{GUI_MODULE}.askyesno", return_value=True) as ask:
            view._on_calibrate_voltage()

        message = ask.call_args.args[1]
        assert "BATT_VOLT_MULT: 10.1 → 10.3525" in message
        assert ask.call_args.kwargs["icon"] == "question"
        assert parameter_editor.current_step_parameters["BATT_VOLT_MULT"].get_new_value() == pytest.approx(10.3525)
        assert "10.1 → 10.3525" in view.calibration_result.get()
        assert "upload box is ticked" in view.calibration_result.get()
        base_window = cast("MagicMock", view.base_window)
        base_window.repopulate_parameter_table_without_skipping.assert_called_once()
        base_window.repopulate_parameter_table.assert_not_called()
        base_window.parameter_editor_table.repopulate_table.assert_not_called()

    def test_simple_mode_reminder_does_not_mention_the_hidden_upload_box(self, view: BatteryMonitorView) -> None:
        """
        In Simple mode the reminder does not mention the upload box, which that mode hides.

        GIVEN: The parameter editor is in Simple mode, which uploads every row of the step
        WHEN: The user enters 12.3 V and confirms
        THEN: The result tells the user to upload without mentioning an upload box
        """
        cast("MagicMock", view.base_window).gui_complexity = "simple"
        view.measured_voltage.set("12.3")
        with patch(f"{GUI_MODULE}.askyesno", return_value=True):
            view._on_calibrate_voltage()

        result = view.calibration_result.get()
        assert 'Press "Upload selected params to FC"' in result
        assert "upload box" not in result

    def test_user_can_calibrate_second_battery(self, view: BatteryMonitorView, parameter_editor: MagicMock) -> None:
        """
        User can calibrate second battery.

        GIVEN: Battery 2 reports 8.00 V with BATT2_VOLT_MULT 11
        WHEN: The user selects it, enters 8.4 V with a decimal comma and confirms
        THEN: BATT2_VOLT_MULT becomes 11.55 and BATT_VOLT_MULT is unchanged.
        """
        view.calibration_battery_combobox.current(1)
        view.measured_voltage.set("8,4")
        with patch(f"{GUI_MODULE}.askyesno", return_value=True):
            view._on_calibrate_voltage()

        assert parameter_editor.current_step_parameters["BATT2_VOLT_MULT"].get_new_value() == pytest.approx(11.55)
        assert parameter_editor.current_step_parameters["BATT_VOLT_MULT"].get_new_value() == 10.1

    def test_declining_leaves_table_unchanged(self, view: BatteryMonitorView, parameter_editor: MagicMock) -> None:
        """
        Declining leaves table unchanged.

        GIVEN: A large difference that needs confirmation
        WHEN: The user declines
        THEN: The dialog showed a warning, the table is unchanged and it is refreshed without skipping the step,
              because the live reads behind the proposal may have changed a row's FC value.
        """
        view.measured_voltage.set("16")
        with patch(f"{GUI_MODULE}.askyesno", return_value=False) as ask:
            view._on_calibrate_voltage()

        assert ask.call_args.kwargs["icon"] == "warning"
        assert "33%" in ask.call_args.args[1]
        assert parameter_editor.current_step_parameters["BATT_VOLT_MULT"].get_new_value() == 10.1
        assert view.calibration_result.get() == ""
        cast("MagicMock", view.base_window).repopulate_parameter_table_without_skipping.assert_called_once()

    @pytest.mark.parametrize("text", ["", "twelve", "12.6V"])
    def test_non_numeric_input_shows_guidance(self, view: BatteryMonitorView, text: str) -> None:
        """
        Non numeric input shows guidance.

        GIVEN: A measured voltage that is not a number
        WHEN: The user presses the button
        THEN: An error with an example value is shown and no dialog asks to confirm.
        """
        view.measured_voltage.set(text)
        with patch(f"{GUI_MODULE}.showerror") as error, patch(f"{GUI_MODULE}.askyesno") as ask:
            view._on_calibrate_voltage()

        assert "for example 12.6" in error.call_args.args[1]
        ask.assert_not_called()

    def test_calculation_error_is_shown(self, view: BatteryMonitorView, flight_controller: MagicMock) -> None:
        """
        Calculation error is shown.

        GIVEN: The FC reports 0.1 V
        WHEN: The user enters a voltage and presses the button
        THEN: The near-zero error is shown, nothing is staged, an earlier result is cleared and the table is refreshed
              without skipping the step, because a live read before the error may have changed a row's FC value.
        """
        flight_controller.get_battery_statuses.return_value = ({0: (0.1, 0.0)}, "")
        view.calibration_result.set("BATT_VOLT_MULT is already 10.1 in the parameter table.")
        view.measured_voltage.set("12.3")
        with patch(f"{GUI_MODULE}.showerror") as error, patch(f"{GUI_MODULE}.askyesno") as ask:
            view._on_calibrate_voltage()

        assert "too low" in error.call_args.args[1]
        ask.assert_not_called()
        assert view.calibration_result.get() == ""
        cast("MagicMock", view.base_window).repopulate_parameter_table_without_skipping.assert_called_once()

    def test_table_is_refreshed_when_a_live_read_changes_a_rows_fc_value(
        self, view: BatteryMonitorView, flight_controller: MagicMock
    ) -> None:
        """
        A row that now differs from the FC must show, even with "only changed" on, so it is uploaded.

        GIVEN: The last download says BATT_VOLT_MULT is 10.1, but the FC now uses 10.5
        WHEN: The user presses the button
        THEN: The error is shown and the parameter table is refreshed without skipping the step
        """
        base_window = cast("MagicMock", view.base_window)
        table = base_window.parameter_editor_table
        table.repopulate_table.reset_mock()
        fc_parameters = flight_controller.fc_parameters

        def fetch_param(name: str, timeout: int = 5) -> float:  # noqa: ARG001 # pylint: disable=unused-argument
            # Like the real backend, the value read is written to the cache
            value = 10.5 if name == "BATT_VOLT_MULT" else float(fc_parameters[name])
            fc_parameters[name] = value
            return value

        flight_controller.fetch_param.side_effect = fetch_param
        view.measured_voltage.set("12.3")
        with patch(f"{GUI_MODULE}.showerror") as error, patch(f"{GUI_MODULE}.askyesno") as ask:
            view._on_calibrate_voltage()

        assert "BATT_VOLT_MULT on the flight controller is 10.5" in error.call_args.args[1]
        ask.assert_not_called()
        # The table's own refresh would skip the step if the live read left no row that differs
        base_window.repopulate_parameter_table_without_skipping.assert_called_once()
        table.repopulate_table.assert_not_called()

    def test_value_the_fc_already_holds_says_there_is_nothing_to_upload(
        self, view: BatteryMonitorView, parameter_editor: MagicMock
    ) -> None:
        """
        Calibrating can replace an earlier staged value with the one the FC already has.

        GIVEN: The table holds an un-uploaded BATT_VOLT_MULT of 10.5, and the FC has 10.1 and reports 12.00 V
        WHEN: The user enters 12.0 V and confirms
        THEN: The table holds 10.1 again and the result says there is nothing to upload
        """
        parameter_editor.current_step_parameters["BATT_VOLT_MULT"].set_new_value("10.5")
        view.measured_voltage.set("12.0")
        with patch(f"{GUI_MODULE}.askyesno", return_value=True):
            view._on_calibrate_voltage()

        assert parameter_editor.current_step_parameters["BATT_VOLT_MULT"].get_new_value() == pytest.approx(10.1)
        assert "nothing to upload" in view.calibration_result.get()
        assert "Upload selected params" not in view.calibration_result.get()

    def test_unchanged_value_is_reported(self, view: BatteryMonitorView) -> None:
        """
        Unchanged value is reported.

        GIVEN: The multimeter agrees with the FC to within the parameter tolerance
        WHEN: The user confirms
        THEN: The result shows the value the table kept, not the proposed one.
        """
        view.measured_voltage.set("12.0012")
        with patch(f"{GUI_MODULE}.askyesno", return_value=True):
            view._on_calibrate_voltage()
        assert "already 10.1 in the parameter table, within tolerance of 10.101" in view.calibration_result.get()
        assert "nothing to upload" in view.calibration_result.get()

    def test_recalibrating_a_value_staged_but_not_uploaded_reminds_to_upload(
        self, view: BatteryMonitorView, parameter_editor: MagicMock
    ) -> None:
        """
        Repeating a calibration keeps the value staged before, which is still not on the FC.

        GIVEN: The user staged 10.3525 for BATT_VOLT_MULT and did not upload it; the FC still has 10.1
        WHEN: The user enters the same 12.3 V again and confirms
        THEN: The table keeps 10.3525 and the result reminds the user to tick the row and upload it
        """
        view.measured_voltage.set("12.3")
        with patch(f"{GUI_MODULE}.askyesno", return_value=True):
            view._on_calibrate_voltage()
            view._on_calibrate_voltage()

        assert parameter_editor.current_step_parameters["BATT_VOLT_MULT"].get_new_value() == pytest.approx(10.3525)
        result = view.calibration_result.get()
        assert "already 10.3525 in the parameter table" in result
        assert "upload box is ticked" in result
        assert "nothing to upload" not in result

    def test_apply_error_is_shown(self, view: BatteryMonitorView, parameter_editor: MagicMock) -> None:
        """
        Apply error is shown.

        GIVEN: The parameter leaves the table while the confirmation dialog is open
        WHEN: The user confirms
        THEN: An error is shown.
        """
        view.measured_voltage.set("12.3")

        def confirm_after_table_change(*_args: object, **_kwargs: object) -> bool:
            parameter_editor.current_step_parameters.clear()
            return True

        with (
            patch(f"{GUI_MODULE}.askyesno", side_effect=confirm_after_table_change),
            patch(f"{GUI_MODULE}.showerror") as error,
        ):
            view._on_calibrate_voltage()
        assert "not in this step" in error.call_args.args[1]

    def test_disabled_button_ignores_enter_key(self, view: BatteryMonitorView, flight_controller: MagicMock) -> None:
        """
        Disabled button ignores enter key.

        GIVEN: Calibration is unavailable
        WHEN: The calibrate action is triggered by the Return key binding
        THEN: Nothing happens.
        """
        flight_controller.fc_parameters["BATT_MONITOR"] = 8
        view._update_battery_status()
        with patch(f"{GUI_MODULE}.showerror") as error, patch(f"{GUI_MODULE}.askyesno") as ask:
            view._on_calibrate_voltage()
        error.assert_not_called()
        ask.assert_not_called()
