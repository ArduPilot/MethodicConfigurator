#!/usr/bin/env python3

"""
Behavior-driven tests for the plane servo output setup Tkinter plugin.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2026 Allister779

SPDX-License-Identifier: GPL-3.0-or-later
"""

from collections.abc import Generator
from tkinter import ttk
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from ardupilot_methodic_configurator.plugins.data_model_plane_servo_setup import PlaneServoSetupDataModel
from ardupilot_methodic_configurator.plugins.frontend_tkinter_plane_servo_setup import (
    PlaneServoSetupView,
    register_plane_servo_setup_plugin,
)
from ardupilot_methodic_configurator.plugins.plugin_constants import PLUGIN_PLANE_SERVO_SETUP
from ardupilot_methodic_configurator.plugins.plugin_factory import PluginFactory

# pytest injects fixtures by matching the test function parameter name.
# pylint: disable=redefined-outer-name

_MODULE = "ardupilot_methodic_configurator.plugins.frontend_tkinter_plane_servo_setup"


@pytest.fixture
def plane_view(tk_root, mocker, staging_editor_factory) -> Generator[SimpleNamespace, None, None]:
    """A real view on a QuadPlane with four reported outputs; dialogs are isolated."""
    editor = staging_editor_factory(fc_parameters={"Q_ENABLE": 1, "SERVO1_FUNCTION": 4})
    current_step = editor.current_step_parameters
    model = PlaneServoSetupDataModel(
        SimpleNamespace(banner_text_buffer=["RCOut: PWM:1-4"]),  # type: ignore[arg-type]
        SimpleNamespace(doc_dict={}, vehicle_components_fs=SimpleNamespace(data={})),  # type: ignore[arg-type]
        editor,
    )
    dialogs = SimpleNamespace(
        showinfo=mocker.patch(f"{_MODULE}.showinfo"),
        showerror=mocker.patch(f"{_MODULE}.showerror"),
        askyesno=mocker.patch(f"{_MODULE}.askyesno", return_value=True),
        refresh=mocker.patch(f"{_MODULE}.refresh_parameter_editor_table"),
    )
    parent = ttk.Frame(tk_root)
    view = PlaneServoSetupView(parent, model, SimpleNamespace())  # type: ignore[arg-type]
    try:
        yield SimpleNamespace(view=view, editor=editor, dialogs=dialogs, steps=current_step)
    finally:
        parent.destroy()


def _choose(view: PlaneServoSetupView, output: int, code: int) -> None:
    """Select a function in an output's dropdown the way the user does."""
    view.function_selected[code].set(True)
    view._refresh_choices()  # pylint: disable=protected-access
    view.output_function[output].set(view.model.function_for_code(code).display)
    view._on_assignment_changed()  # pylint: disable=protected-access


class TestPlaneServoSetupView:
    """The user assigns plane functions and travel limits, then accepts them."""

    def test_registration_works_without_a_flight_controller(self, mocker) -> None:
        """
        Registration works without a flight controller.

        GIVEN: The plugin is registered
        WHEN: The factory is asked whether it needs a flight controller
        THEN: It does not, so the setup can be done offline
        """
        factory = PluginFactory()
        mocker.patch(f"{_MODULE}.plugin_factory", factory)

        register_plane_servo_setup_plugin()

        assert factory.requires_flight_controller(PLUGIN_PLANE_SERVO_SETUP) is False

    def test_user_sees_one_row_per_reported_output(self, plane_view) -> None:
        """
        User sees one row per reported output.

        GIVEN: The banner reports outputs 1-4
        WHEN: The view opens
        THEN: Four outputs are listed and SERVO1 shows its current Aileron function
        """
        assert plane_view.view.outputs == [1, 2, 3, 4]
        assert plane_view.view.output_function[1].get() == "Aileron (4)"

    def test_dropdowns_offer_disabled_and_the_ticked_functions(self, plane_view) -> None:
        """
        Dropdowns offer disabled and the ticked functions.

        GIVEN: The user ticks Elevator
        WHEN: The dropdown choices refresh
        THEN: Each dropdown offers Disabled, Aileron (in use) and Elevator
        """
        view = plane_view.view
        view.function_selected[19].set(True)
        view._refresh_choices()  # pylint: disable=protected-access

        values = list(view.output_combobox[2].cget("values"))

        assert values[0] == "Disabled (0)"
        assert "Aileron (4)" in values
        assert "Elevator (19)" in values

    def test_motor_on_two_outputs_shows_a_warning(self, plane_view) -> None:
        """
        Motor on two outputs shows a warning.

        GIVEN: The user assigns Motor 1 to SERVO2 and SERVO3
        WHEN: The assignments change
        THEN: A warning names both outputs and motors cannot use safe travel
        """
        view = plane_view.view
        _choose(view, 2, 33)
        _choose(view, 3, 33)

        assert "SERVO2, SERVO3" in view.warning_text.get()
        assert view.output_safe_check[2].instate(["disabled"])

    def test_safe_button_ticks_servos_only(self, plane_view) -> None:
        """
        Safe button ticks servos only.

        GIVEN: SERVO1 Aileron and SERVO2 Throttle
        WHEN: The user presses "Use safe travel on all servos"
        THEN: SERVO1 is safe and SERVO2 (a throttle) is not
        """
        view = plane_view.view
        _choose(view, 2, 70)

        view._set_all_safe(safe=True)  # pylint: disable=protected-access

        assert view.output_safe[1].get()
        assert not view.output_safe[2].get()

    def test_accept_stages_parameters_and_refreshes_the_table(self, plane_view) -> None:
        """
        Accept stages parameters and refreshes the table.

        GIVEN: SERVO1 Aileron with safe travel
        WHEN: The user accepts the setup
        THEN: The safe travel is staged and the parameter table refreshes
        """
        view = plane_view.view
        view.output_safe[1].set(True)

        view._on_accept()  # pylint: disable=protected-access

        assert plane_view.steps["SERVO1_MIN"].get_new_value() == 1400
        plane_view.dialogs.showinfo.assert_called_once()
        plane_view.dialogs.refresh.assert_called_once()

    def test_user_can_cancel_when_warned_about_a_duplicate_motor(self, plane_view) -> None:
        """
        User can cancel when warned about a duplicate motor.

        GIVEN: Motor 1 is on two outputs
        WHEN: The user accepts and answers No to the warning
        THEN: Nothing is staged
        """
        view = plane_view.view
        _choose(view, 2, 33)
        _choose(view, 3, 33)
        plane_view.dialogs.askyesno.return_value = False

        view._on_accept()  # pylint: disable=protected-access

        assert plane_view.steps == {}

    @pytest.mark.parametrize("values", [("1600", "1500", "1400"), ("abc", "1500", "1600")])
    def test_bad_safe_values_are_refused(self, plane_view: SimpleNamespace, values: tuple[str, str, str]) -> None:
        """
        Bad safe values are refused.

        GIVEN: Safe travel values that are out of order or not numbers
        WHEN: The user accepts with a safe servo
        THEN: An error is shown and nothing is staged
        """
        view = plane_view.view
        view.output_safe[1].set(True)
        for variable, value in zip(view.safe_travel_vars, values, strict=True):
            variable.set(value)

        view._on_accept()  # pylint: disable=protected-access

        plane_view.dialogs.showerror.assert_called_once()
        assert plane_view.steps == {}

    def test_user_adjusted_safe_values_are_staged(self, plane_view) -> None:
        """
        User adjusted safe values are staged.

        GIVEN: The user types 1450/1500/1550 as safe travel
        WHEN: They accept with SERVO1 safe
        THEN: SERVO1 gets those values
        """
        view = plane_view.view
        view.output_safe[1].set(True)
        for variable, value in zip(view.safe_travel_vars, ("1450", "1500", "1550"), strict=True):
            variable.set(value)

        view._on_accept()  # pylint: disable=protected-access

        assert plane_view.steps["SERVO1_MAX"].get_new_value() == 1550

    def test_lifecycle_hooks_do_not_fail(self, plane_view) -> None:
        """
        Lifecycle hooks do not fail.

        GIVEN: An open view
        WHEN: The editor activates, deactivates, suspends and resumes it
        THEN: Nothing fails
        """
        view = plane_view.view
        view.on_activate()
        view.on_deactivate()
        view.on_suspend()
        view.on_resume()

    def test_unticking_a_function_clears_it_from_outputs(self, plane_view: SimpleNamespace) -> None:
        """
        Unticking a function removes it from every output that uses it.

        GIVEN: Elevator is assigned to SERVO2 and SERVO3, and Aileron to SERVO1
        WHEN: The user unticks Elevator
        THEN: SERVO2 and SERVO3 go back to Disabled, Elevator leaves the dropdowns and SERVO1 keeps Aileron
        """
        view = plane_view.view
        _choose(view, 2, 19)
        _choose(view, 3, 19)

        view.function_selected[19].set(False)
        view._on_function_toggled(19)  # pylint: disable=protected-access

        assert view.output_function[2].get() == "Disabled (0)"
        assert view.output_function[3].get() == "Disabled (0)"
        assert "Elevator (19)" not in view.output_combobox[4].cget("values")
        assert view.output_function[1].get() == "Aileron (4)"

    def test_assigned_functions_are_red_in_an_open_dropdown(self, plane_view: SimpleNamespace) -> None:
        """
        Functions already used on an output show in red when a dropdown opens.

        GIVEN: Aileron is on SERVO1 and Rudder is ticked but not assigned
        WHEN: The user opens the SERVO2 dropdown
        THEN: Aileron is red, Rudder and Disabled keep the normal colour
        """
        view = plane_view.view
        view.function_selected[21].set(True)
        view._refresh_choices()  # pylint: disable=protected-access
        combobox = view.output_combobox[2]
        if combobox.tk.call("tk", "windowingsystem") == "aqua":
            pytest.skip("On macOS the combobox dropdown is a native menu without a Tk listbox to colour")
        listbox = f"{combobox.tk.call('ttk::combobox::PopdownWindow', combobox)}.f.l"
        combobox.tk.call("ttk::combobox::ConfigureListbox", combobox)

        view._mark_assigned_items(combobox)  # pylint: disable=protected-access

        colours = {
            str(value): str(combobox.tk.call(listbox, "itemcget", index, "-foreground"))
            for index, value in enumerate(combobox.cget("values"))
        }
        assert colours == {"Disabled (0)": "", "Aileron (4)": "red", "Rudder (21)": ""}

    @pytest.mark.parametrize("sequence", ["<MouseWheel>", "<Button-4>", "<Button-5>"])
    def test_mouse_wheel_never_changes_a_dropdown(self, plane_view: SimpleNamespace, sequence: str) -> None:
        """
        The mouse wheel over a dropdown scrolls the page instead of changing the function.

        GIVEN: SERVO1 shows Aileron and Rudder is also offered
        WHEN: The user turns the mouse wheel over the SERVO1 dropdown
        THEN: SERVO1 still shows Aileron and the page scroll handler gets the event
        """
        view = plane_view.view
        view.function_selected[21].set(True)
        view._refresh_choices()  # pylint: disable=protected-access
        view.scroll.on_mouse_wheel = MagicMock()

        result = view._scroll_page_instead(SimpleNamespace(delta=-120, num=5))  # pylint: disable=protected-access

        assert result == "break"
        view.scroll.on_mouse_wheel.assert_called_once()
        assert view.output_combobox[1].bind(sequence)
        assert view.output_function[1].get() == "Aileron (4)"

    def test_tilt_motors_can_be_ticked_only_with_a_tilt_servo(self, plane_view) -> None:
        """
        Tilt motors can be ticked only with a tilt servo.

        GIVEN: Motor 1 on SERVO2 and no tilt servo
        WHEN: The user assigns a front tilt servo to SERVO3
        THEN: Motor 1 becomes tickable, Motor 2 (no output) stays greyed out
        """
        view = plane_view.view
        _choose(view, 2, 33)
        assert view.tilt_motor_check[1].instate(["disabled"])
        assert "set to 0" in view.tilt_status.get()

        _choose(view, 3, 41)

        assert not view.tilt_motor_check[1].instate(["disabled"])
        assert view.tilt_motor_check[2].instate(["disabled"])
        assert "set to 1" in view.tilt_status.get()

    def test_accepting_tilt_stages_enable_and_mask(self, plane_view) -> None:
        """
        Accepting tilt stages enable and mask.

        GIVEN: Motor 1 on SERVO2, a tilt servo on SERVO3 and Motor 1 ticked as tilting
        WHEN: The user accepts the setup
        THEN: Q_TILT_ENABLE 1 and Q_TILT_MASK 1 are staged
        """
        view = plane_view.view
        _choose(view, 2, 33)
        _choose(view, 3, 41)
        view.tilt_motor_selected[1].set(True)

        view._on_accept()  # pylint: disable=protected-access

        assert plane_view.steps["Q_TILT_ENABLE"].get_new_value() == 1
        assert plane_view.steps["Q_TILT_MASK"].get_new_value() == 1

    def test_tilt_servo_without_ticked_motors_is_not_accepted(self, plane_view) -> None:
        """
        Tilt servo without ticked motors is not accepted.

        GIVEN: A tilt servo is assigned but no motor is ticked as tilting
        WHEN: The user accepts the setup
        THEN: An error is shown and nothing is staged
        """
        view = plane_view.view
        _choose(view, 2, 33)
        _choose(view, 3, 41)

        view._on_accept()  # pylint: disable=protected-access

        plane_view.dialogs.showerror.assert_called_once()
        assert "Q_TILT_ENABLE" not in plane_view.steps

    def test_colouring_is_skipped_on_macos(self, plane_view: SimpleNamespace) -> None:
        """
        Colouring is skipped on macOS.

        GIVEN: Tk reports the aqua (macOS) windowing system
        WHEN: A dropdown opens
        THEN: No colouring is attempted, so no Tcl error is raised
        """
        view = plane_view.view
        real_call = view.tk.call
        calls: list[tuple] = []

        def fake_call(*args: object) -> object:
            calls.append(args)
            return "aqua" if args == ("tk", "windowingsystem") else real_call(*args)

        # Restored before the fixture destroys the view, which needs the real Tcl interpreter.
        with patch.object(view, "tk", SimpleNamespace(call=fake_call)):
            view._mark_assigned_items(view.output_combobox[2])  # pylint: disable=protected-access

        assert calls == [("tk", "windowingsystem")]


def test_single_dual_frame_asks_tailsitter_or_bicopter(tk_root, mocker, staging_editor_factory) -> None:
    """
    Single/Dual frame asks tailsitter or bicopter.

    GIVEN: A Single/Dual frame with Throttle left/right and a tilt servo, type not known yet
    WHEN: The user picks bicopter, then vectored tailsitter
    THEN: The status asks first, then the motors become tickable, then they are greyed out again
    """
    mocker.patch(f"{_MODULE}.showerror")
    editor = staging_editor_factory(
        fc_parameters={"Q_ENABLE": 1, "SERVO1_FUNCTION": 73, "SERVO2_FUNCTION": 74, "SERVO3_FUNCTION": 75}
    )
    model = PlaneServoSetupDataModel(
        SimpleNamespace(banner_text_buffer=["RCOut: PWM:1-4"]),  # type: ignore[arg-type]
        SimpleNamespace(  # type: ignore[arg-type]
            doc_dict={},
            vehicle_components_fs=SimpleNamespace(
                data={"Components": {"Frame": {"Specifications": {"Frame class": "Single/Dual"}}}}
            ),
        ),
        editor,
    )
    parent = ttk.Frame(tk_root)
    try:
        view = PlaneServoSetupView(parent, model, SimpleNamespace())  # type: ignore[arg-type]
        assert "Choose whether" in view.tilt_status.get()
        assert view.tilt_motor_check[1].instate(["disabled"])

        view.single_dual_choice.set("bicopter")
        view._on_single_dual_changed()  # pylint: disable=protected-access
        assert not view.tilt_motor_check[1].instate(["disabled"])

        view.single_dual_choice.set("tailsitter")
        view._on_single_dual_changed()  # pylint: disable=protected-access
        assert view.tilt_motor_check[1].instate(["disabled"])
        assert "Tailsitter" in view.tilt_status.get()
    finally:
        parent.destroy()


def test_frame_change_in_the_component_editor_rebuilds_the_view(tk_root, mocker, staging_editor_factory) -> None:
    """
    A frame class changed in the inline component editor shows the tailsitter or bicopter choice.

    GIVEN: A Quad QuadPlane view with a tilt servo and a function the user unticked
    WHEN: The frame class becomes Single/Dual and the user accepts
    THEN: The view is rebuilt with the choice, nothing is staged, and the user's choices are kept
    """
    showinfo = mocker.patch(f"{_MODULE}.showinfo")
    mocker.patch(f"{_MODULE}.showerror")
    editor = staging_editor_factory(fc_parameters={"Q_ENABLE": 1, "SERVO1_FUNCTION": 73, "SERVO2_FUNCTION": 74})
    components = {"Components": {"Frame": {"Specifications": {"Frame class": "Quad"}}}}
    model = PlaneServoSetupDataModel(
        SimpleNamespace(banner_text_buffer=["RCOut: PWM:1-4"]),  # type: ignore[arg-type]
        SimpleNamespace(doc_dict={}, vehicle_components_fs=SimpleNamespace(data=components)),  # type: ignore[arg-type]
        editor,
    )
    parent = ttk.Frame(tk_root)
    try:
        view = PlaneServoSetupView(parent, model, SimpleNamespace())  # type: ignore[arg-type]
        _choose(view, 3, 75)
        view.function_selected[4].set(False)  # the user unticks Elevator
        view.output_safe[4].set(False)
        assert not view.sync_with_frame()

        components["Components"]["Frame"]["Specifications"]["Frame class"] = "Single/Dual"
        view._on_accept()  # pylint: disable=protected-access

        showinfo.assert_called_once()
        assert "Q_TILT_ENABLE" not in editor.current_step_parameters
        assert "Choose whether" in view.tilt_status.get()
        assert view.output_function[3].get() == model.function_for_code(75).display
        assert not view.function_selected[4].get()
        assert view.function_selected[75].get()
    finally:
        parent.destroy()


def test_safe_values_edited_back_to_the_preset_are_applied(plane_view) -> None:
    """
    Safe values typed back to the preset still count as an edit.

    GIVEN: SERVO1 already has narrowed travel 1300/1500/1700 and its Safe box starts ticked
    WHEN: The user types the preset 1400/1500/1600 again and accepts
    THEN: SERVO1 gets 1400/1500/1600 instead of "Nothing to change"
    """
    view = plane_view.view
    view.model._parameter_editor.fc_parameters.update(  # pylint: disable=protected-access
        {"SERVO1_MIN": 1300, "SERVO1_TRIM": 1500, "SERVO1_MAX": 1700}
    )
    view.output_safe[1].set(True)
    for variable, value in zip(view.safe_travel_vars, ("1400", "1500", "1600"), strict=True):
        variable.set(value)

    view._on_accept()  # pylint: disable=protected-access

    assert plane_view.steps["SERVO1_MIN"].get_new_value() == 1400
    assert plane_view.steps["SERVO1_MAX"].get_new_value() == 1600


def test_function_no_longer_offered_returns_to_the_current_value(tk_root, mocker, staging_editor_factory) -> None:
    """
    A motor chosen on a QuadPlane goes back to the output's current function when the frame stops being one.

    GIVEN: A Quad frame (no Q_ENABLE yet) where the user picked Motor 1 for SERVO2 without accepting
    WHEN: The frame class becomes Undefined and the view is rebuilt
    THEN: SERVO2 shows its current function again, so the dropdown matches what Accept writes
    """
    mocker.patch(f"{_MODULE}.showinfo")
    editor = staging_editor_factory(fc_parameters={"SERVO1_FUNCTION": 4, "SERVO2_FUNCTION": 19})
    components = {"Components": {"Frame": {"Specifications": {"Frame class": "Quad"}}}}
    model = PlaneServoSetupDataModel(
        SimpleNamespace(banner_text_buffer=["RCOut: PWM:1-4"]),  # type: ignore[arg-type]
        SimpleNamespace(doc_dict={}, vehicle_components_fs=SimpleNamespace(data=components)),  # type: ignore[arg-type]
        editor,
    )
    parent = ttk.Frame(tk_root)
    try:
        view = PlaneServoSetupView(parent, model, SimpleNamespace())  # type: ignore[arg-type]
        _choose(view, 2, 33)

        components["Components"]["Frame"]["Specifications"]["Frame class"] = "Undefined"
        assert view.sync_with_frame()

        assert view.output_function[2].get() == model.function_for_code(19).display
        assert view.current_setup()[2].function == 19
        assert view.output_function[1].get() == model.function_for_code(4).display
    finally:
        parent.destroy()


def test_tri_tiltrotor_motors_can_be_ticked_after_a_tailsitter_setup(tk_root, staging_editor_factory) -> None:
    """
    Going back to a Tri tiltrotor after a Single/Dual tailsitter lets the user tick the tilting motors.

    GIVEN: Q_TAILSIT_ENABLE 1 is left from a tailsitter setup and the frame is now Tri with a tilt servo
    WHEN: The view opens
    THEN: The motor boxes for assigned motors can be ticked and Q_TILT_ENABLE will be set to 1
    """
    editor = staging_editor_factory(
        fc_parameters={
            "Q_ENABLE": 1,
            "Q_TAILSIT_ENABLE": 1,
            "SERVO1_FUNCTION": 33,
            "SERVO2_FUNCTION": 34,
            "SERVO3_FUNCTION": 35,
            "SERVO4_FUNCTION": 41,
        },
        staged={"Q_TAILSIT_ENABLE": 1},
    )
    model = PlaneServoSetupDataModel(
        SimpleNamespace(banner_text_buffer=["RCOut: PWM:1-4"]),  # type: ignore[arg-type]
        SimpleNamespace(  # type: ignore[arg-type]
            doc_dict={},
            vehicle_components_fs=SimpleNamespace(data={"Components": {"Frame": {"Specifications": {"Frame class": "Tri"}}}}),
        ),
        editor,
    )
    parent = ttk.Frame(tk_root)
    try:
        view = PlaneServoSetupView(parent, model, SimpleNamespace())  # type: ignore[arg-type]

        assert not view.tilt_motor_check[1].instate(["disabled"])
        assert not view.tilt_motor_check[2].instate(["disabled"])
        assert view.tilt_motor_check[4].instate(["disabled"])
        assert "set to 1" in view.tilt_status.get()
    finally:
        parent.destroy()


def test_switching_to_and_from_tri_rebuilds_the_motor_7_safe_box(tk_root, staging_editor_factory) -> None:
    """
    A frame class switched to or from Tri in the component editor updates output 7's Safe box.

    GIVEN: A Quad QuadPlane view with Motor 7 on SERVO7, so its Safe box is disabled
    WHEN: The frame class becomes Tri, then Quad again
    THEN: The view is rebuilt each time; the Safe box is usable on Tri and disabled again on Quad
    """
    editor = staging_editor_factory(fc_parameters={"Q_ENABLE": 1, "SERVO7_FUNCTION": 39})
    components = {"Components": {"Frame": {"Specifications": {"Frame class": "Quad"}}}}
    model = PlaneServoSetupDataModel(
        SimpleNamespace(banner_text_buffer=["RCOut: PWM:1-8"]),  # type: ignore[arg-type]
        SimpleNamespace(doc_dict={}, vehicle_components_fs=SimpleNamespace(data=components)),  # type: ignore[arg-type]
        editor,
    )
    parent = ttk.Frame(tk_root)
    try:
        view = PlaneServoSetupView(parent, model, SimpleNamespace())  # type: ignore[arg-type]
        assert view.output_safe_check[7].instate(["disabled"])

        components["Components"]["Frame"]["Specifications"]["Frame class"] = "Tri"
        assert view.sync_with_frame()
        assert view.output_function[7].get() == model.function_for_code(39).display
        assert not view.output_safe_check[7].instate(["disabled"])

        components["Components"]["Frame"]["Specifications"]["Frame class"] = "Quad"
        assert view.sync_with_frame()
        assert view.output_safe_check[7].instate(["disabled"])
    finally:
        parent.destroy()


def test_destroy_removes_the_safe_travel_traces(plane_view) -> None:
    """
    Closing the view removes its Safe-travel traces, so Tcl no longer holds the view.

    GIVEN: An open view whose Safe travel entries are traced
    WHEN: The view is destroyed
    THEN: No trace is left on the Safe travel variables
    """
    view = plane_view.view
    variables = view.safe_travel_vars
    assert all(variable.trace_info() for variable in variables)

    view.destroy()

    assert not any(variable.trace_info() for variable in variables)
