#!/usr/bin/env python3

"""
Behavior-driven tests for the control surface setup Tkinter plugin.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2026 Allister779

SPDX-License-Identifier: GPL-3.0-or-later
"""

import tkinter as tk
from collections.abc import Callable, Generator
from time import monotonic
from tkinter import ttk
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from ardupilot_methodic_configurator.backend_filesystem_program_settings import ProgramSettings
from ardupilot_methodic_configurator.data_model_mcp_dto import McpRequestError
from ardupilot_methodic_configurator.data_model_mcp_tool_policy import TOOLS
from ardupilot_methodic_configurator.frontend_tkinter_mcp_bridge import EditorSession, Request
from ardupilot_methodic_configurator.plugins.data_model_control_surface_setup import (
    TILT_SETTING_PARAMETERS,
    ControlSurfaceSetupDataModel,
    ControlSurfaceSetupError,
    EndpointKind,
    PlaneMode,
    SaveResult,
    ServoChannel,
    StickAxis,
)
from ardupilot_methodic_configurator.plugins.frontend_tkinter_control_surface_setup import (
    ControlSurfaceSetupView,
    _LiveSpinbox,
    register_control_surface_setup_plugin,
)
from ardupilot_methodic_configurator.plugins.plugin_constants import PLUGIN_CONTROL_SURFACE_SETUP
from ardupilot_methodic_configurator.plugins.plugin_factory import PluginModelContext, plugin_factory
from ardupilot_methodic_configurator.plugins.plugin_protocol import PluginPauseReason

# pylint: disable=redefined-outer-name,protected-access

MODULE = "ardupilot_methodic_configurator.plugins.frontend_tkinter_control_surface_setup"
AILERON = ServoChannel(1, 4, "Aileron")
TILT = ServoChannel(6, 75, "Tilt Motor Front Left")


def _model(*, tilt_rotor: bool = False) -> MagicMock:
    model = MagicMock(spec=ControlSurfaceSetupDataModel)
    model.control_surface_channels.return_value = [AILERON]
    model.tilt_servo_channels.return_value = [TILT] if tilt_rotor else []
    model.is_tilt_rotor.return_value = tilt_rotor
    model.tilt_setup_problem.return_value = ""
    model.tilt_type.return_value = 0
    model.tilt_type_options.return_value = {0: "Continuous"}
    model.tilt_setting_value.return_value = 0
    model.tilt_endpoints.return_value = (EndpointKind.MAX, EndpointKind.MIN)
    model.is_servo_reversed.return_value = False
    model.is_rc_reversed.return_value = False
    model.rc_channel.side_effect = lambda axis: {StickAxis.ROLL: 1, StickAxis.PITCH: 2, StickAxis.YAW: 4}[axis]
    model.servo_endpoint.return_value = 1500
    model.servo_endpoint_range_warning.return_value = ""
    model.q_options_bits.return_value = {
        10: ("Disarmed Yaw Tilt", "Disarmed Yaw Tilt-enable motor tilt for yaw when disarmed")
    }
    model.is_q_option_set.return_value = False
    model.tilt_lock_problem.return_value = ""
    model.trim_needs_mechanical_adjustment.side_effect = lambda trim: abs(trim - 1500) > 50
    model.rudder_mix_warning.return_value = ""
    model.battery_voltage_status.return_value = (True, "Battery voltage 12.40V")
    model.current_mode_name.return_value = "FBWA"
    model.servo_pwm.return_value = 1510
    model.pending_reboot_parameters.return_value = []
    model.read_and_stage_parameters.return_value = SaveResult(staged=["SERVO1_REVERSED"])
    model.bench_command_problem.return_value = ""
    model.is_vectored_yaw.return_value = False
    model.tilt_parameters.return_value = ["SERVO6_REVERSED", "SERVO6_MIN", "SERVO6_MAX"]
    return model


def _widgets(widget: tk.Misc, kind: type) -> list:
    found = []
    for child in widget.winfo_children():
        if isinstance(child, kind):
            found.append(child)
        found.extend(_widgets(child, kind))
    return found


@pytest.fixture
def view_env(tk_root, mocker) -> Generator[SimpleNamespace, None, None]:
    """A real view with a mocked model and isolated dialogs."""
    dialogs = SimpleNamespace(
        showerror=mocker.patch(f"{MODULE}.showerror"),
        showinfo=mocker.patch(f"{MODULE}.showinfo"),
        showwarning=mocker.patch(f"{MODULE}.showwarning"),
    )
    parent = ttk.Frame(tk_root)
    model = _model(tilt_rotor=True)
    base_window = SimpleNamespace(root=tk_root, parameter_editor_table=MagicMock(), gui_complexity="simple")
    view = ControlSurfaceSetupView(parent, model, base_window)  # type: ignore[arg-type]
    try:
        yield SimpleNamespace(view=view, model=model, dialogs=dialogs, base_window=base_window)
    finally:
        view.destroy()
        parent.destroy()


@pytest.mark.parametrize("text", ["11", ""], ids=["partial-number", "empty"])
@pytest.mark.parametrize(
    ("tool_name", "arguments"),
    [
        ("amc_set_parameter_values", {"changes": []}),
        ("amc_get_fc_parameters", {"names": ["SERVO6_MIN"], "source": "live"}),
    ],
    ids=["edit", "live-read"],
)
def test_assistant_request_waits_for_uncommitted_tilt_endpoint(
    view_env: SimpleNamespace, monkeypatch: pytest.MonkeyPatch, text: str, tool_name: str, arguments: dict
) -> None:
    """
    Keep the assistant from committing an in-progress servo edit.

    GIVEN: The user is typing in a tilt servo endpoint spinbox.
    WHEN: An assistant requests a parameter edit or a live read.
    THEN: The editor returns BUSY and preserves the text without sending a servo endpoint.
    """
    view = view_env.view
    spinbox = view._endpoint_spinboxes["tilt_hover_6"]
    spinbox.delete(0, tk.END)
    spinbox.insert(0, text)
    step = "tilt.param"
    window = MagicMock(editor_workflow_active=False, controller_reader_busy=False)
    window.current_plugin_view = view
    window.navigation_lock.locked = False
    window.parameter_editor.current_file = step
    window.commit_focused_parameter_edit.side_effect = lambda: spinbox.event_generate("<FocusOut>", when="now")
    monkeypatch.setattr(ProgramSettings, "get_setting", lambda _key: False)
    session = EditorSession(window)
    tool = next(tool for tool in TOOLS if tool.name == tool_name)
    request = Request(
        tool, {"editor_session_id": session.session_id, "expected_step": step, **arguments}, monotonic() + 10, MagicMock()
    )

    with pytest.raises(McpRequestError) as error:
        session.dispatch(request)

    assert error.value.result.data["code"] == "BUSY"
    assert spinbox.get() == text
    view_env.model.set_servo_endpoint.assert_not_called()
    view_env.dialogs.showerror.assert_not_called()
    window.commit_focused_parameter_edit.assert_not_called()
    window.root.focus_set.assert_not_called()
    window.refresh_live_parameters.assert_not_called()


class TestLayout:
    """The user sees one tab per setup stage."""

    def test_tilt_rotor_gets_a_fourth_tab(self, view_env: SimpleNamespace) -> None:
        """GIVEN Q_TILT_ENABLE=1 WHEN the view opens THEN four tabs are shown."""
        assert len(view_env.view.notebook.tabs()) == 4

    def test_plain_plane_has_three_tabs(self, tk_root, mocker) -> None:
        """GIVEN a plane without tilt rotors WHEN the view opens THEN the tilt tab is omitted."""
        mocker.patch(f"{MODULE}.showerror")
        parent = ttk.Frame(tk_root)
        view = ControlSurfaceSetupView(parent, _model(), SimpleNamespace(root=tk_root))  # type: ignore[arg-type]
        try:
            assert len(view.notebook.tabs()) == 3
        finally:
            view.destroy()
            parent.destroy()

    def test_stick_tab_offers_fbwa_and_manual(self, view_env: SimpleNamespace) -> None:
        """GIVEN the stick direction tab WHEN shown THEN FBWA and MANUAL buttons sit side by side."""
        tab = view_env.view.nametowidget(view_env.view.notebook.tabs()[1])
        labels = []

        def collect(widget: object) -> None:
            for child in widget.winfo_children():  # type: ignore[attr-defined]
                if isinstance(child, ttk.Button):
                    labels.append(child.cget("text"))
                collect(child)

        collect(tab)
        assert labels[:2] == ["Switch to FBWA", "Switch to MANUAL"]

    def test_trim_tab_has_no_simulated_sticks(self, view_env: SimpleNamespace) -> None:
        """GIVEN the trim and travel tab WHEN shown THEN it has no slider widgets."""
        tab = view_env.view.nametowidget(view_env.view.notebook.tabs()[2])
        scales = []

        def collect(widget: object) -> None:
            for child in widget.winfo_children():  # type: ignore[attr-defined]
                if isinstance(child, tk.Scale):
                    scales.append(child)
                collect(child)

        collect(tab)
        assert not scales

    def test_live_pwm_is_displayed(self, view_env: SimpleNamespace) -> None:
        """GIVEN telemetry WHEN the timer runs THEN the PWM labels show the output."""
        view_env.view._on_telemetry_timer()
        assert any(label.cget("text") == "1510 µs" for _channel, label in view_env.view._pwm_labels)

    def test_each_tab_offers_read_from_flight_controller(self, view_env: SimpleNamespace) -> None:
        """GIVEN the view WHEN shown THEN the button that records values says it reads from the FC."""
        labels = [button.cget("text") for button in _widgets(view_env.view, ttk.Button)]
        assert labels.count("Read from flight controller") == 5
        assert "Acknowledge settings" not in labels
        assert "Save to flight controller" not in labels

    def test_vectored_yaw_shows_the_bench_yaw_hint(self, tk_root, mocker) -> None:
        """GIVEN a vectored-yaw tilt-rotor WHEN the tilt tab opens THEN it explains Q_OPTIONS bit 10."""
        mocker.patch(f"{MODULE}.showerror")
        model = _model(tilt_rotor=True)
        model.is_vectored_yaw.return_value = True
        parent = ttk.Frame(tk_root)
        view = ControlSurfaceSetupView(parent, model, SimpleNamespace(root=tk_root))  # type: ignore[arg-type]
        try:
            shown = [label.cget("text") for label in _widgets(view, ttk.Label) if label.winfo_manager()]
            assert any("Q_OPTIONS bit 10" in text for text in shown)
            assert any("repeat both adjustments" in text for text in shown)
        finally:
            view.destroy()
            parent.destroy()

    def test_tilt_type_texts_follow_a_changed_type(self, view_env: SimpleNamespace) -> None:
        """
        GIVEN the step opened with Q_TILT_TYPE 0 (Continuous).

        WHEN the user changes it to 2 THEN the type is named Vectored yaw and the bench yaw hint appears, and
        both go back when it is changed back.
        """
        model = view_env.model
        model.tilt_type_options.return_value = {0: "Continuous", 2: "Vectored yaw"}
        view = view_env.view
        assert view._tilt_type_label is not None
        assert view._vectored_yaw_hint is not None
        view._on_tilt_setting("Q_TILT_TYPE", 0)
        assert view._tilt_type_label.cget("text") == "Continuous"
        assert not view._vectored_yaw_hint.winfo_manager()
        model.tilt_type.return_value = 2
        model.is_vectored_yaw.return_value = True
        view._on_tilt_setting("Q_TILT_TYPE", 2)
        assert view._tilt_type_label.cget("text") == "Vectored yaw"
        assert view._vectored_yaw_hint.winfo_manager()
        model.tilt_type.return_value = 0
        model.is_vectored_yaw.return_value = False
        view._sync_controls()
        assert view._tilt_type_label.cget("text") == "Continuous"
        assert not view._vectored_yaw_hint.winfo_manager()

    def test_tilt_tab_records_the_models_tilt_parameters(self, view_env: SimpleNamespace) -> None:
        """GIVEN the tilt tab WHEN reading back THEN the model's tilt parameter list is used."""
        tilt_tab = view_env.view.nametowidget(view_env.view.notebook.tabs()[3])
        read = [b for b in _widgets(tilt_tab, ttk.Button) if b.cget("text") == "Read from flight controller"]
        assert len(read) == 2
        read[0].invoke()
        assert view_env.model.read_and_stage_parameters.call_args.args[0] == [*TILT_SETTING_PARAMETERS, "Q_OPTIONS"]
        read[1].invoke()
        names = view_env.model.read_and_stage_parameters.call_args.args[0]
        assert names == ["SERVO6_REVERSED", "SERVO6_MIN", "SERVO6_MAX"]


class TestTiltRangeWarning:
    """Tilt end points outside the usual range are written and flagged, not blocked."""

    def test_out_of_range_tilt_end_point_shows_a_warning(self, view_env: SimpleNamespace) -> None:
        """GIVEN the model warns about SERVO6_MAX WHEN the tilt tab refreshes THEN the warning is shown beside it."""
        view_env.model.servo_endpoint_range_warning.return_value = "SERVO6_MAX is outside the usual range"
        view_env.view._refresh_tilt_endpoints()
        tilt_tab = view_env.view.nametowidget(view_env.view.notebook.tabs()[3])
        texts = [label.cget("text") for label in _widgets(tilt_tab, ttk.Label)]
        assert "SERVO6_MAX is outside the usual range" in texts

    def test_tilt_arrows_reach_beyond_2200(self, view_env: SimpleNamespace) -> None:
        """GIVEN the tilt end point fields THEN their arrows go past the documented 2200 µs."""
        spinbox = next(s for key, s in view_env.view._endpoint_spinboxes.items() if key.startswith("tilt_"))
        assert float(spinbox.cget("to")) > 2200


class TestQOptionsDisplay:
    """The tilt tab offers Q_OPTIONS as named checkboxes."""

    @staticmethod
    def _q_option_checks(view_env: SimpleNamespace) -> list[ttk.Checkbutton]:
        tilt_tab = view_env.view.nametowidget(view_env.view.notebook.tabs()[3])
        return [c for c in _widgets(tilt_tab, ttk.Checkbutton) if c.cget("text") == "10 Disarmed Yaw Tilt"]

    def test_ticking_a_bit_writes_it(self, view_env: SimpleNamespace) -> None:
        """GIVEN the Q_OPTIONS checkboxes WHEN Disarmed Yaw Tilt is ticked THEN bit 10 is set."""
        checks = self._q_option_checks(view_env)
        assert len(checks) == 1
        checks[0].invoke()
        view_env.model.set_q_option.assert_called_once_with(10, enabled=True)

    def test_rejected_write_restores_the_checkbox(self, view_env: SimpleNamespace) -> None:
        """GIVEN the FC refuses the write WHEN the bit is ticked THEN the user sees why and the box is cleared again."""
        view_env.model.set_q_option.side_effect = ControlSurfaceSetupError("armed")
        check = self._q_option_checks(view_env)[0]
        check.invoke()
        assert view_env.view._q_option_vars[10].get() is False

    def test_missing_metadata_points_to_the_parameter_table(self, tk_root, mocker) -> None:
        """GIVEN no Q_OPTIONS metadata WHEN the tilt tab opens THEN the user is told where to set it."""
        mocker.patch(f"{MODULE}.showerror")
        model = _model(tilt_rotor=True)
        model.q_options_bits.return_value = {}
        parent = ttk.Frame(tk_root)
        view = ControlSurfaceSetupView(parent, model, SimpleNamespace(root=tk_root))  # type: ignore[arg-type]
        try:
            tilt_tab = view.nametowidget(view.notebook.tabs()[3])
            texts = [label.cget("text") for label in _widgets(tilt_tab, ttk.Label)]
            assert any("Q_OPTIONS bit descriptions are not available" in text for text in texts)
        finally:
            view.destroy()
            parent.destroy()


class TestPausedLink:
    """Nothing is written while an upload or connection recovery owns the link."""

    def test_suspend_drops_a_scheduled_write(self, view_env: SimpleNamespace) -> None:
        """GIVEN an arrow click scheduled a write WHEN the plugin is suspended THEN the write is dropped."""
        spinbox = view_env.view._endpoint_spinboxes["SERVO1_TRIM"]
        spinbox._var.set("1520")
        spinbox._schedule()
        view_env.view.on_suspend()
        assert spinbox._pending is None
        view_env.model.set_servo_endpoint.assert_not_called()

    def test_focus_out_while_suspended_sends_nothing(self, view_env: SimpleNamespace) -> None:
        """GIVEN the plugin is suspended WHEN a typed value is committed THEN nothing is written."""
        view_env.view.on_suspend()
        spinbox = view_env.view._endpoint_spinboxes["SERVO1_TRIM"]
        spinbox._var.set("1520")
        spinbox.commit()
        view_env.model.set_servo_endpoint.assert_not_called()
        view_env.dialogs.showerror.assert_not_called()

    def test_read_back_while_suspended_sends_nothing(self, view_env: SimpleNamespace) -> None:
        """GIVEN the plugin is suspended WHEN Read from flight controller runs THEN no request is sent."""
        view_env.view.on_suspend()
        view_env.view._save(["SERVO1_TRIM"], "reason")
        view_env.model.read_and_stage_parameters.assert_not_called()

    def test_resume_takes_fc_changes_and_allows_writes(self, view_env: SimpleNamespace) -> None:
        """GIVEN a suspended plugin WHEN resumed THEN FC changes are taken in and writes work again."""
        view_env.view.on_suspend()
        view_env.view.on_resume()
        view_env.model.reconcile_after_pause.assert_called_once()
        view_env.view._on_endpoint(AILERON, EndpointKind.TRIM, 1520)
        view_env.model.set_servo_endpoint.assert_called_once_with(AILERON, EndpointKind.TRIM, 1520)
        view_env.view.on_deactivate()

    def test_resume_names_the_remapped_rc_channel(self, view_env: SimpleNamespace) -> None:
        """
        GIVEN RCMAP_ROLL changed from 1 to 3 while the plugin was paused.

        WHEN it resumes THEN the roll row and its tooltip name RC3, the channel its checkbox now writes.
        """
        label, tooltip = view_env.view._rc_axis_texts[StickAxis.ROLL]
        assert "RC1" in label.cget("text")
        view_env.view.on_suspend()
        view_env.model.rc_channel.side_effect = lambda axis: {StickAxis.ROLL: 3, StickAxis.PITCH: 2, StickAxis.YAW: 4}[axis]
        view_env.view.on_resume()
        assert "RC3" in label.cget("text")
        assert "RC3_REVERSED" in tooltip.text
        view_env.view.on_deactivate()

    def test_activation_reads_the_rc_map_before_refreshing_the_rows(self, view_env: SimpleNamespace, mocker) -> None:
        """GIVEN a paused view WHEN it resumes THEN RCMAP_* is read from the FC before the stick rows are refreshed."""
        view_env.view.on_suspend()
        order = mocker.MagicMock()
        view_env.model.refresh_rc_map.side_effect = lambda: order("read")
        mocker.patch.object(view_env.view, "_sync_controls", side_effect=lambda: order("sync"))
        view_env.view.on_resume()
        assert [c.args[0] for c in order.call_args_list][:2] == ["read", "sync"]
        view_env.view.on_deactivate()

    def test_activation_skips_the_rc_map_after_a_failed_tilt_type_read(self, view_env: SimpleNamespace) -> None:
        """GIVEN Q_TILT_TYPE cannot be read WHEN the view resumes THEN RCMAP_* is not read, so a dead link costs one wait."""
        view_env.view.on_suspend()
        view_env.model.refresh_tilt_type.return_value = False
        view_env.model.refresh_rc_map.reset_mock()
        view_env.view.on_resume()
        view_env.model.refresh_rc_map.assert_not_called()
        view_env.view.on_deactivate()

    def test_activation_discards_stale_telemetry_and_refreshes_tilt_type(self, view_env: SimpleNamespace) -> None:
        """GIVEN a paused view WHEN it resumes THEN queued telemetry is dropped and Q_TILT_TYPE is read again."""
        view_env.view.on_suspend()
        view_env.model.discard_stale_telemetry.reset_mock()
        view_env.model.refresh_tilt_type.reset_mock()
        view_env.view.on_resume()
        view_env.model.discard_stale_telemetry.assert_called_once()
        view_env.model.refresh_tilt_type.assert_called_once()


class TestTiltRebootLock:
    """A pending Q_TILT_TYPE reboot locks the tilt calibration controls."""

    def test_pending_reboot_locks_tilt_controls(self, view_env: SimpleNamespace) -> None:
        """GIVEN Q_TILT_TYPE needs a reboot THEN the tilt controls and tilt mode buttons are disabled and explained."""
        view_env.model.tilt_lock_problem.return_value = "Reboot the flight controller"
        view_env.view._update_mode()
        assert view_env.view._tilt_reboot_label.cget("text") == "Reboot the flight controller"
        assert view_env.view._tilt_controls
        assert all(widget.instate(["disabled"]) for widget in view_env.view._tilt_controls)
        assert all(button.instate(["disabled"]) for button in view_env.view._tilt_mode_buttons)
        other_buttons = [b for b in view_env.view._mode_buttons if b not in view_env.view._tilt_mode_buttons]
        assert other_buttons
        assert not any(button.instate(["disabled"]) for button in other_buttons)

    def test_reboot_unlocks_tilt_controls(self, view_env: SimpleNamespace) -> None:
        """GIVEN a pending reboot WHEN it is done THEN the tilt controls are enabled again."""
        view_env.model.tilt_lock_problem.return_value = "Reboot the flight controller"
        view_env.view._update_mode()
        view_env.model.tilt_lock_problem.return_value = ""
        view_env.view._update_mode()
        assert view_env.view._tilt_reboot_label.cget("text") == ""
        assert not any(widget.instate(["disabled"]) for widget in view_env.view._tilt_controls)

    def test_typed_tilt_type_blocks_the_tilt_mode_button(self, view_env: SimpleNamespace, mocker) -> None:
        """GIVEN a typed Q_TILT_TYPE not yet written WHEN a tilt mode button is clicked THEN no mode is sent."""
        view_env.view._update_mode()
        button = view_env.view._tilt_mode_buttons[0]
        assert not button.instate(["disabled"])

        def commit_tilt_type() -> None:
            view_env.model.tilt_lock_problem.return_value = "Reboot the flight controller"

        mocker.patch.object(view_env.view, "_commit_pending_edits", side_effect=commit_tilt_type)
        button.invoke()
        view_env.model.set_flight_mode.assert_not_called()
        view_env.dialogs.showerror.assert_called_once()
        assert button.instate(["disabled"])


class TestBenchSafetyDisplay:
    """The user sees why mode buttons are unavailable."""

    def test_mode_buttons_disable_and_explain_while_armed(self, view_env: SimpleNamespace) -> None:
        """GIVEN the model reports the vehicle armed WHEN the mode updates THEN buttons disable and the reason shows."""
        view_env.model.bench_command_problem.return_value = "The vehicle is armed. Disarm it before using this setup."
        view_env.view._update_mode()
        assert all(button.instate(["disabled"]) for button in view_env.view._mode_buttons)
        assert "armed" in view_env.view._mode_var.get()

    def test_mode_buttons_enable_when_disarmed(self, view_env: SimpleNamespace) -> None:
        """GIVEN a fresh disarmed heartbeat WHEN the mode updates THEN the buttons are enabled."""
        view_env.model.bench_command_problem.return_value = ""
        view_env.view._update_mode()
        assert view_env.view._mode_buttons
        assert not any(button.instate(["disabled"]) for button in view_env.view._mode_buttons)
        assert view_env.view._mode_var.get() == "Flight mode: FBWA"


class TestLiveSpinbox:
    """Numeric fields write only when the user changed the value."""

    @staticmethod
    def _spinbox(view_env: SimpleNamespace) -> _LiveSpinbox:
        return view_env.view._endpoint_spinboxes["SERVO1_TRIM"]

    def test_leaving_an_untouched_field_writes_nothing(self, view_env: SimpleNamespace) -> None:
        """GIVEN SERVO1_TRIM shows 1500 WHEN focus leaves it unchanged THEN nothing is written."""
        self._spinbox(view_env).commit()
        view_env.model.set_servo_endpoint.assert_not_called()

    def test_edited_value_is_written_once(self, view_env: SimpleNamespace) -> None:
        """GIVEN the user types 1520 WHEN focus leaves twice THEN SERVO1_TRIM is written once."""
        spinbox = self._spinbox(view_env)
        spinbox._var.set("1520")
        spinbox.commit()
        spinbox.commit()
        view_env.model.set_servo_endpoint.assert_called_once_with(AILERON, EndpointKind.TRIM, 1520)

    def test_value_shown_by_the_model_is_not_written_back(self, view_env: SimpleNamespace) -> None:
        """GIVEN the view displays 1480 from the model WHEN focus leaves THEN nothing is written."""
        spinbox = self._spinbox(view_env)
        spinbox.set_value(1480)
        spinbox.commit()
        view_env.model.set_servo_endpoint.assert_not_called()

    def test_non_numeric_text_is_rejected_and_restored(self, view_env: SimpleNamespace) -> None:
        """GIVEN the user types text WHEN focus leaves THEN an error shows, the old value returns and nothing is written."""
        spinbox = self._spinbox(view_env)
        spinbox._var.set("abc")
        spinbox.commit()
        view_env.dialogs.showerror.assert_called_once()
        assert spinbox._var.get() == "1500"
        view_env.model.set_servo_endpoint.assert_not_called()

    def test_tilt_angle_can_be_changed_repeatedly(self, view_env: SimpleNamespace) -> None:
        """GIVEN Q_TILT_YAW_ANGLE WHEN the user enters 20, then 25, then 20 again THEN each value is written."""
        spinbox = view_env.view._endpoint_spinboxes["Q_TILT_YAW_ANGLE"]
        for text in ("20", "25", "20"):
            spinbox._var.set(text)
            spinbox.commit()
        values = [call.args for call in view_env.model.set_tilt_setting.call_args_list]
        assert values == [("Q_TILT_YAW_ANGLE", 20.0), ("Q_TILT_YAW_ANGLE", 25.0), ("Q_TILT_YAW_ANGLE", 20.0)]

    def test_typed_value_is_written_before_reading_back(self, view_env: SimpleNamespace) -> None:
        """
        GIVEN the user typed 22 into Q_TILT_YAW_ANGLE without pressing Enter.

        WHEN the tilt settings' Read from flight controller is clicked THEN 22 is written before the values are read back.
        """
        order: list[str] = []
        view_env.model.set_tilt_setting.side_effect = lambda name, value: order.append(f"write {name}={value:g}")
        view_env.model.read_and_stage_parameters.side_effect = lambda names, _reason: (
            order.append("read back") or SaveResult(staged=list(names))
        )
        view_env.view._endpoint_spinboxes["Q_TILT_YAW_ANGLE"]._var.set("22")
        tilt_tab = view_env.view.nametowidget(view_env.view.notebook.tabs()[3])
        read = [b for b in _widgets(tilt_tab, ttk.Button) if b.cget("text") == "Read from flight controller"]
        read[0].invoke()
        assert order == ["write Q_TILT_YAW_ANGLE=22", "read back"]

    def test_typed_value_is_written_before_switching_mode(self, view_env: SimpleNamespace) -> None:
        """GIVEN a typed but unconfirmed SERVO1_TRIM WHEN a mode button is clicked THEN the trim is written first."""
        order: list[str] = []
        view_env.model.set_servo_endpoint.side_effect = lambda _channel, _kind, value: order.append(f"write {value}")
        view_env.model.set_flight_mode.side_effect = lambda mode: order.append(f"mode {mode.name}")
        self._spinbox(view_env)._var.set("1510")
        view_env.view._switch_mode(PlaneMode.MANUAL)
        assert order == ["write 1510", "mode MANUAL"]


class TestActions:
    """Controls write live and report failures."""

    def test_mode_switch_requires_battery_power(self, view_env: SimpleNamespace) -> None:
        """GIVEN low battery WHEN switching to FBWA THEN the mode is not changed and the user is told why."""
        view_env.model.battery_voltage_status.return_value = (False, "too low")
        view_env.view._switch_mode(PlaneMode.FBWA)
        view_env.model.set_flight_mode.assert_not_called()
        view_env.dialogs.showerror.assert_called_once()

    def test_mode_switch_commands_the_model(self, view_env: SimpleNamespace) -> None:
        """GIVEN battery power WHEN switching to MANUAL THEN the model switches mode."""
        view_env.view._switch_mode(PlaneMode.MANUAL)
        view_env.model.set_flight_mode.assert_called_once_with(PlaneMode.MANUAL)

    def test_invalid_endpoint_shows_error_and_resyncs(self, view_env: SimpleNamespace) -> None:
        """GIVEN the model rejects a value WHEN editing THEN an error is shown."""
        view_env.model.set_servo_endpoint.side_effect = ControlSurfaceSetupError("bad")
        view_env.view._on_endpoint(AILERON, EndpointKind.TRIM, 1000)
        view_env.dialogs.showerror.assert_called_once()

    def test_fractional_pwm_is_rejected(self, view_env: SimpleNamespace) -> None:
        """GIVEN a fractional value WHEN editing THEN nothing is written."""
        view_env.view._on_endpoint(AILERON, EndpointKind.TRIM, 1500.5)
        view_env.model.set_servo_endpoint.assert_not_called()

    def test_trim_warning_appears_beyond_50_us(self, view_env: SimpleNamespace) -> None:
        """GIVEN TRIM=1600 WHEN updated THEN a mechanical adjustment warning is shown."""
        view_env.model.servo_endpoint.return_value = 1600
        view_env.view._update_trim_warning(AILERON)
        assert "50" in view_env.view._trim_warnings[1].cget("text")

    def test_save_refreshes_parameter_table(self, view_env: SimpleNamespace) -> None:
        """GIVEN a successful save THEN the user is informed and the table refreshes."""
        view_env.view._save(["SERVO1_REVERSED"], "reason")
        view_env.dialogs.showinfo.assert_called_once()
        view_env.base_window.parameter_editor_table.repopulate_table.assert_called_once()

    def test_read_back_refreshes_the_controls(self, view_env: SimpleNamespace, mocker) -> None:
        """GIVEN the read changes Q_TILT_TYPE WHEN reading back THEN the fields are refreshed to the new mapping."""
        sync = mocker.patch.object(view_env.view, "_sync_controls")
        view_env.view._save(["Q_TILT_TYPE"], "reason")
        sync.assert_called_once()

    def test_reboot_is_requested_when_needed(self, view_env: SimpleNamespace) -> None:
        """GIVEN a reboot-required parameter WHEN saving THEN a reboot warning is shown."""
        view_env.model.pending_reboot_parameters.return_value = ["Q_TILT_TYPE"]
        view_env.view._save(["Q_TILT_TYPE"], "reason")
        assert any("Q_TILT_TYPE" in str(c.args) for c in view_env.dialogs.showwarning.call_args_list)


class TestLifecycle:
    """Leaving the step stops timers and undoes temporary state."""

    def test_deactivate_shuts_model_down_and_cancels_timers(self, view_env: SimpleNamespace) -> None:
        """GIVEN an active view WHEN deactivated THEN timers stop and overrides and mode are restored."""
        view_env.view.on_deactivate()
        view_env.model.shutdown.assert_called_once()
        assert view_env.view._telemetry_timer is None
        assert view_env.view._battery_timer is None

    @pytest.mark.parametrize("reason", list(PluginPauseReason))
    def test_suspend_stops_polling_without_commands_and_resume_restarts(
        self, view_env: SimpleNamespace, reason: PluginPauseReason
    ) -> None:
        """GIVEN an active view WHEN suspended for any reason THEN polling stops, nothing is sent, and resume restarts it."""
        view_env.view.on_suspend(reason)
        assert view_env.view._telemetry_timer is None
        view_env.model.release_link.assert_called_once()
        view_env.model.set_flight_mode.assert_not_called()
        view_env.model.shutdown.assert_not_called()
        view_env.view.on_resume()
        assert view_env.view._telemetry_timer is not None


class TestRegistration:  # pylint: disable=too-few-public-methods
    """The plugin registers with the factory and requires an FC."""

    def test_plugin_registers_with_model_factory(self) -> None:
        """GIVEN registration WHEN queried THEN the plugin exists and requires a flight controller."""
        register_control_surface_setup_plugin()
        assert plugin_factory.is_registered(PLUGIN_CONTROL_SURFACE_SETUP)
        assert plugin_factory.requires_flight_controller(PLUGIN_CONTROL_SURFACE_SETUP)
        context = PluginModelContext(
            flight_controller=MagicMock(fc_parameters={}),
            local_filesystem=MagicMock(),
            parameter_editor=MagicMock(),
        )
        assert isinstance(plugin_factory.create_model(PLUGIN_CONTROL_SURFACE_SETUP, context), ControlSurfaceSetupDataModel)


class TestRebootButton:
    """The tilt settings offer a reboot, so a Q_TILT_TYPE change takes effect without a power cycle."""

    @pytest.fixture
    def reboot_env(self, view_env: SimpleNamespace, mocker) -> SimpleNamespace:
        """The view with a navigation lock, a stubbed progress window and a confirmation dialog."""
        view_env.base_window.navigation_lock = MagicMock()
        view_env.progress = mocker.patch(f"{MODULE}.ProgressWindow")
        mocker.patch(f"{MODULE}.is_macos_sequoia_or_older", return_value=False)
        view_env.askyesno = mocker.patch(f"{MODULE}.askyesno", return_value=True)
        return view_env

    def test_tilt_settings_offer_a_reboot(self, view_env: SimpleNamespace) -> None:
        """GIVEN a tilt-rotor WHEN the tilt tab is shown THEN a Reboot flight controller button sits in the settings."""
        assert view_env.view._reboot_button is not None
        assert view_env.view._reboot_button.cget("text") == "Reboot flight controller"

    def test_confirmed_reboot_reloads_the_step(self, reboot_env: SimpleNamespace) -> None:
        """
        GIVEN the user confirms the reboot.

        WHEN it completes THEN the step takes the downloaded values, restarts telemetry and refreshes the table.
        """
        reboot_env.model.reconcile_after_pause.reset_mock()
        reboot_env.model.discard_stale_telemetry.reset_mock()
        reboot_env.base_window.parameter_editor_table.repopulate_table.reset_mock()
        reboot_env.view._reboot_flight_controller()
        reboot_env.model.reboot_flight_controller.assert_called_once()
        reboot_env.model.release_link.assert_called()
        reboot_env.model.reconcile_after_pause.assert_called_once()
        reboot_env.model.discard_stale_telemetry.assert_called_once()
        reboot_env.base_window.parameter_editor_table.repopulate_table.assert_called_once()
        reboot_env.base_window.navigation_lock.release.assert_called_once()
        reboot_env.progress.return_value.destroy.assert_called_once()
        assert reboot_env.view._active

    def test_declined_reboot_sends_nothing(self, reboot_env: SimpleNamespace) -> None:
        """GIVEN the user declines the confirmation WHEN rebooting THEN nothing is sent and polling continues."""
        reboot_env.askyesno.return_value = False
        reboot_env.view._reboot_flight_controller()
        reboot_env.model.reboot_flight_controller.assert_not_called()
        assert reboot_env.view._active

    def test_armed_vehicle_is_not_rebooted(self, reboot_env: SimpleNamespace) -> None:
        """GIVEN an armed vehicle WHEN rebooting THEN the reason is shown without asking to confirm."""
        reboot_env.model.bench_command_problem.return_value = "The vehicle is armed."
        reboot_env.view._reboot_flight_controller()
        reboot_env.dialogs.showerror.assert_called_once()
        reboot_env.askyesno.assert_not_called()
        reboot_env.model.reboot_flight_controller.assert_not_called()

    def test_failed_reboot_is_shown_and_the_step_resumes(self, reboot_env: SimpleNamespace) -> None:
        """GIVEN the FC does not reconnect WHEN rebooting THEN the error is shown, and the lock and window are released."""
        reboot_env.model.reboot_flight_controller.side_effect = ControlSurfaceSetupError("no heartbeat")
        reboot_env.view._reboot_flight_controller()
        assert "no heartbeat" in reboot_env.dialogs.showerror.call_args.args[1]
        reboot_env.base_window.navigation_lock.release.assert_called_once()
        reboot_env.progress.return_value.destroy.assert_called_once()
        assert reboot_env.view._active

    def test_unexpected_reboot_error_still_resumes_the_step(self, reboot_env: SimpleNamespace) -> None:
        """
        GIVEN the reboot fails with an error the plugin does not expect, e.g. writing complete.param.

        WHEN rebooting THEN the error still reaches AMC, but the step resumes polling instead of staying paused.
        """
        reboot_env.model.reboot_flight_controller.side_effect = OSError("disk full")
        reboot_env.model.reconcile_after_pause.reset_mock()
        with pytest.raises(OSError, match="disk full"):
            reboot_env.view._reboot_flight_controller()
        reboot_env.model.reconcile_after_pause.assert_called_once()
        reboot_env.base_window.navigation_lock.release.assert_called_once()
        reboot_env.progress.return_value.destroy.assert_called_once()
        assert reboot_env.view._active
        assert not reboot_env.view._link_released

    def test_restart_and_download_progress_are_shown(self, reboot_env: SimpleNamespace) -> None:
        """GIVEN a reboot WHEN the FC reconnects and its parameters download THEN the window shows each stage."""

        def reboot(restart: Callable[[int, int], None], download: Callable[[int, int], None]) -> None:
            restart(100, 100)
            download(250, 1000)

        reboot_env.model.reboot_flight_controller.side_effect = reboot
        reboot_env.view._reboot_flight_controller()
        messages = [c.args[2] for c in reboot_env.progress.return_value.update_progress_bar_with_message.call_args_list]
        assert messages == ["Flight Controller connected", "Downloaded 250 of 1000 parameters"]

    def test_older_macos_reboots_on_a_worker(self, reboot_env: SimpleNamespace, mocker) -> None:
        """GIVEN macOS Sequoia or older WHEN rebooting THEN the reboot runs as the progress window's task."""
        mocker.patch(f"{MODULE}.is_macos_sequoia_or_older", return_value=True)
        window = reboot_env.progress.return_value
        window.run_task.side_effect = lambda task, **_kwargs: task(MagicMock())
        reboot_env.view._reboot_flight_controller()
        window.run_task.assert_called_once()
        reboot_env.model.reboot_flight_controller.assert_called_once()

    def test_paused_step_does_not_reboot(self, reboot_env: SimpleNamespace) -> None:
        """GIVEN another owner holds the link WHEN the reboot button is clicked THEN nothing happens."""
        reboot_env.view.on_suspend()
        reboot_env.view._reboot_flight_controller()
        reboot_env.askyesno.assert_not_called()
        reboot_env.model.reboot_flight_controller.assert_not_called()

    def test_button_is_disabled_while_commands_are_blocked(self, view_env: SimpleNamespace) -> None:
        """GIVEN no fresh disarmed heartbeat WHEN the mode display updates THEN the reboot button is disabled."""
        button = view_env.view._reboot_button
        view_env.model.bench_command_problem.return_value = "Waiting for a heartbeat from the flight controller..."
        view_env.view._update_mode()
        assert button.instate(["disabled"])
        view_env.model.bench_command_problem.return_value = ""
        view_env.view._update_mode()
        assert not button.instate(["disabled"])
