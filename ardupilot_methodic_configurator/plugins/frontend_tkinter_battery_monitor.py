"""
GUI for battery monitor plugin.

This file implements the Tkinter frontend for the battery monitor plugin following
the Model-View separation pattern.

The BatteryMonitorView class provides:
- Real-time battery voltage and current display
- Color-coded voltage status indication
- Voltage calibration of analog monitors from a multimeter reading

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2024-2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

import tkinter as tk
from argparse import ArgumentParser, Namespace
from logging import debug as logging_debug
from logging import error as logging_error
from logging import warning as logging_warning
from math import isnan
from tkinter import Frame, ttk
from tkinter.messagebox import askyesno, showerror

from ardupilot_methodic_configurator import _
from ardupilot_methodic_configurator.__main__ import (
    ApplicationState,
    initialize_flight_controller,
    setup_logging,
)
from ardupilot_methodic_configurator.common_arguments import add_common_arguments
from ardupilot_methodic_configurator.frontend_tkinter_base_window import BaseWindow
from ardupilot_methodic_configurator.frontend_tkinter_scroll_frame import ScrollFrame
from ardupilot_methodic_configurator.frontend_tkinter_show import show_tooltip
from ardupilot_methodic_configurator.plugins.data_model_battery_monitor import (
    BATTERY_UPDATE_INTERVAL_MS,
    BatteryMonitorDataModel,
    VoltageCalibrationProposal,
    format_voltage,
)
from ardupilot_methodic_configurator.plugins.frontend_tkinter_helpers import refresh_parameter_editor_after_calibration
from ardupilot_methodic_configurator.plugins.plugin_constants import PLUGIN_BATTERY_MONITOR
from ardupilot_methodic_configurator.plugins.plugin_factory import PluginModelContext, plugin_factory


class BatteryMonitorView(Frame):  # pylint: disable=too-many-instance-attributes
    """GUI for battery monitor plugin."""

    def __init__(
        self,
        parent: tk.Frame | ttk.Frame,
        model: BatteryMonitorDataModel,
        base_window: BaseWindow,
    ) -> None:
        """
        Initialize the battery monitor view.

        Args:
            parent: Parent widget
            model: Data model for battery monitoring
            base_window: Parent BaseWindow instance

        """
        super().__init__(parent)
        self.model = model
        self.base_window = base_window
        self._timer_id: str | None = None
        self._battery_rows: dict[int, tuple[ttk.Label, ttk.Label, ttk.Label]] = {}
        self._calibration_battery_ids: list[int] = []
        self._calibration_battery_labels: list[str] = []
        self._calibration_selected_id: int | None = None
        self._calibration_paused = False

        # Create UI components (labels initialized in _setup_ui)
        self._setup_ui()
        self._setup_calibration_ui(self.scroll_frame.view_port)
        self._refresh_calibration_controls()

    def _setup_ui(self) -> None:
        """Set up the user interface."""
        # Main container
        self.scroll_frame = ScrollFrame(self)
        self.scroll_frame.pack(fill="both", expand=True)
        main_frame = self.scroll_frame.view_port

        # Info text
        info_text = _(
            "Change the parameters to the right and press\n"
            '"Upload selected params to FC" to see their results.\n'
            "  • Green: Above this battery's arming voltage\n"
            "    (Battery 1 must also be below the motor voltage limit)\n"
            "  • Red: Critical voltage (outside safe range)\n"
            "  • Gray: Battery monitoring disabled or unavailable\n"
        )
        info_label = ttk.Label(main_frame, text=info_text, justify="left")
        info_label.pack(pady=(0, 10))

        # Display each battery as its own row, with its number at the left.
        self.battery_display_container = ttk.Frame(main_frame)
        self.battery_display_container.pack(pady=10)
        for column, heading in enumerate((_("Battery"), _("Voltage"), _("Current"))):
            ttk.Label(self.battery_display_container, text=f"{heading}", font=("TkDefaultFont", 12, "bold")).grid(
                row=0, column=column, sticky="w", padx=12, pady=(0, 6)
            )

        self._display_battery_rows(
            {battery_id: (_("N/A"), _("N/A"), "gray") for battery_id in self.model.get_enabled_battery_ids() or [0]}
        )

    def _setup_calibration_ui(self, parent: tk.Frame | ttk.Frame) -> None:
        """Add the voltage calibration controls below the battery readings."""
        frame = ttk.LabelFrame(parent, text=_("Voltage calibration"))
        frame.pack(fill="x", padx=6, pady=10)
        ttk.Label(
            frame,
            text=_(
                "Measure the battery voltage with a multimeter, enter it here and press the button. "
                "The new voltage multiplier goes into the parameter table; upload it to the flight controller."
            ),
            wraplength=320,
            justify="left",
        ).grid(row=0, column=0, columnspan=2, sticky="w", padx=6, pady=(4, 6))

        battery_label = ttk.Label(frame, text=_("Battery:"))
        battery_label.grid(row=1, column=0, sticky="w", padx=6, pady=2)
        self.calibration_battery = tk.StringVar(self)
        self.calibration_battery_combobox = ttk.Combobox(
            frame, textvariable=self.calibration_battery, state="readonly", width=12
        )
        self.calibration_battery_combobox.grid(row=1, column=1, sticky="w", padx=6, pady=2)
        battery_tooltip = _("The battery whose voltage multiplier you want to calibrate")
        show_tooltip(battery_label, battery_tooltip)
        show_tooltip(self.calibration_battery_combobox, battery_tooltip)
        self.calibration_battery_combobox.bind("<<ComboboxSelected>>", lambda _event: self._refresh_calibration_controls())

        measured_label = ttk.Label(frame, text=_("Measured voltage (V):"))
        measured_label.grid(row=2, column=0, sticky="w", padx=6, pady=2)
        self.measured_voltage = tk.StringVar(self)
        self.measured_voltage_entry = ttk.Entry(frame, textvariable=self.measured_voltage, width=10)
        self.measured_voltage_entry.grid(row=2, column=1, sticky="w", padx=6, pady=2)
        tooltip = _("The battery voltage measured with a multimeter while the flight controller shows its reading")
        show_tooltip(measured_label, tooltip)
        show_tooltip(self.measured_voltage_entry, tooltip)
        self.measured_voltage_entry.bind("<Return>", lambda _event: self._on_calibrate_voltage())

        self.calibrate_button = ttk.Button(frame, text=_("Calculate voltage multiplier"), command=self._on_calibrate_voltage)
        self.calibrate_button.grid(row=3, column=0, columnspan=2, sticky="w", padx=6, pady=4)
        show_tooltip(
            self.calibrate_button,
            _(
                "Calculate the new voltage multiplier from the measured and reported voltages. "
                "You confirm the value before it goes into the parameter table."
            ),
        )

        self.calibration_status = tk.StringVar(self, value="")
        ttk.Label(frame, textvariable=self.calibration_status, wraplength=320, justify="left").grid(
            row=4, column=0, columnspan=2, sticky="w", padx=6, pady=(0, 4)
        )
        self.calibration_result = tk.StringVar(self, value="")
        ttk.Label(frame, textvariable=self.calibration_result, wraplength=320, justify="left").grid(
            row=5, column=0, columnspan=2, sticky="w", padx=6, pady=(0, 4)
        )

    def _selected_calibration_index(self) -> int:
        """
        Return the index of the selected battery, or -1 if none is selected.

        Reads the text variable instead of Combobox.current(), which raises TclError on Tk 9 when nothing is selected.
        """
        selected = self.calibration_battery.get()
        return self._calibration_battery_labels.index(selected) if selected in self._calibration_battery_labels else -1

    def _selected_calibration_battery_id(self) -> int:
        """Return the zero-based ID of the battery selected for calibration."""
        index = self._selected_calibration_index()
        if 0 <= index < len(self._calibration_battery_ids):
            return self._calibration_battery_ids[index]
        return self._calibration_battery_ids[0] if self._calibration_battery_ids else 0

    def _refresh_calibration_controls(self) -> None:
        """Follow battery configuration changes and enable calibration only where it applies."""
        battery_ids = self.model.get_enabled_battery_ids() or [0]
        selected_id = self._selected_calibration_battery_id() if self._calibration_battery_ids else battery_ids[0]
        if battery_ids != self._calibration_battery_ids:
            self._calibration_battery_ids = battery_ids
            self._calibration_battery_labels = [
                _("Battery %(number)d") % {"number": battery_id + 1} for battery_id in battery_ids
            ]
            self.calibration_battery_combobox["values"] = self._calibration_battery_labels
        index = battery_ids.index(selected_id) if selected_id in battery_ids else 0
        if self._selected_calibration_index() != index:
            self.calibration_battery_combobox.current(index)
        if battery_ids[index] != self._calibration_selected_id:
            # A voltage measured on another battery must not be used for this one
            if self._calibration_selected_id is not None:
                self.measured_voltage.set("")
                self.calibration_result.set("")
            self._calibration_selected_id = battery_ids[index]

        if self._calibration_paused:
            reason = _("Voltage calibration is paused while another tool uses the flight controller connection.")
        else:
            reason = self.model.get_voltage_calibration_unavailable_reason(battery_ids[index])
        self.calibration_status.set(reason)
        state = "disabled" if reason else "normal"
        self.calibrate_button.config(state=state)
        self.measured_voltage_entry.config(state=state)

    def _refresh_table_without_skipping(self) -> None:
        """Refresh the parameter table but keep this step open, even if no row differs any more."""
        refresh_parameter_editor_after_calibration(self.base_window, redownload=False, skip_when_no_differences=False)

    def _on_calibrate_voltage(self) -> None:
        """Calculate the new multiplier, ask the user to confirm it and stage it in the parameter table."""
        if self._calibration_paused or str(self.calibrate_button.cget("state")) == "disabled":
            return
        title = _("Voltage calibration")
        try:
            measured_voltage = float(self.measured_voltage.get().strip().replace(",", "."))
        except ValueError:
            showerror(title, _("Enter the measured voltage as a number of volts, for example 12.6."), parent=self)
            return
        battery_id = self._selected_calibration_battery_id()
        try:
            proposal = self.model.propose_voltage_multiplier(battery_id, measured_voltage)
        except ValueError as exc:
            # A live read may have changed a row's FC value before the error, so the row may now differ and must show
            # with "only changed" on. The previous result may no longer match the table, so it is cleared.
            self.calibration_result.set("")
            self._refresh_table_without_skipping()
            showerror(title, str(exc), parent=self)
            return
        if not askyesno(
            title,
            self._calibration_confirmation_text(proposal),
            icon="warning" if proposal.warnings else "question",
            parent=self,
        ):
            # The live reads behind the proposal may have changed a row's FC value
            self._refresh_table_without_skipping()
            return
        try:
            changed = self.model.apply_voltage_calibration(proposal)
        except ValueError as exc:
            showerror(title, str(exc), parent=self)
            return
        on_flight_controller = self.model.table_value_matches_flight_controller(proposal.parameter_name)
        if changed:
            staged = _("{name}: {old} → {new} is in the parameter table.").format(
                name=proposal.parameter_name, old=proposal.old_value_text, new=proposal.new_value_text
            )
        else:
            staged = _("{name} is already {value} in the parameter table, within tolerance of {new}.").format(
                name=proposal.parameter_name,
                value=self.model.get_table_value_text(proposal.parameter_name),
                new=proposal.new_value_text,
            )
        if on_flight_controller:
            # The FC already holds the value, for example after it replaced an earlier staged one
            next_step = _("It is within tolerance of the flight controller's value, so there is nothing to upload.")
        elif getattr(self.base_window, "gui_complexity", "simple") == "simple":
            # Simple mode hides the upload column and uploads every row of the step
            next_step = _('Press "Upload selected params to FC", then check the reported voltage again.')
        else:
            # Also when the table kept a value an earlier calibration staged but nobody uploaded
            next_step = _(
                'Make sure its upload box is ticked, press "Upload selected params to FC", '
                "then check the reported voltage again."
            )
        self.calibration_result.set(f"{staged} {next_step}")
        # Staging can leave no row differing from the FC; the step must stay open to show the result
        self._refresh_table_without_skipping()

    @staticmethod
    def _calibration_confirmation_text(proposal: VoltageCalibrationProposal) -> str:
        """Describe the proposal, its before and after values, and any warnings to confirm."""
        text = _(
            "Battery {number}\nMultimeter: {measured} V\nFlight controller: {reported} V\n\n{name}: {old} → {new}\n"
        ).format(
            number=proposal.battery_id + 1,
            measured=format_voltage(proposal.measured_voltage),
            reported=format_voltage(proposal.reported_voltage),
            name=proposal.parameter_name,
            old=proposal.old_value_text,
            new=proposal.new_value_text,
        )
        if proposal.warnings:
            text += "\n" + "\n\n".join(proposal.warnings) + "\n"
        return text + "\n" + _("Put the new value in the parameter table? Nothing is sent to the flight controller yet.")

    def _update_battery_status(self) -> None:
        """Update one display row for each configured battery monitor."""
        self._display_battery_rows(self._get_battery_display_rows())
        self._refresh_calibration_controls()

    def _display_battery_rows(self, display_rows: dict[int, tuple[str, str, str]]) -> None:
        """Create, update and remove battery labels to reflect the current configuration."""
        active_batteries = set(display_rows)

        for battery_id in set(self._battery_rows) - active_batteries:
            for label in self._battery_rows.pop(battery_id):
                label.destroy()

        for row, (battery_id, (voltage_text, current_text, color)) in enumerate(sorted(display_rows.items()), start=1):
            labels = self._battery_rows.get(battery_id)
            if labels is None:
                labels = (
                    ttk.Label(self.battery_display_container, font=("TkDefaultFont", 12, "bold")),
                    ttk.Label(self.battery_display_container, font=("TkDefaultFont", 16, "bold")),
                    ttk.Label(self.battery_display_container, font=("TkDefaultFont", 16, "bold")),
                )
                self._battery_rows[battery_id] = labels
            battery_label, voltage_label, current_label = labels
            battery_label.config(text=_("Battery %(number)d:") % {"number": battery_id + 1})
            voltage_label.config(text=voltage_text, foreground=color)
            current_label.config(text=current_text)
            for column, label in enumerate(labels):
                label.grid(row=row, column=column, sticky="w", padx=12, pady=4)

            logging_debug(
                _("Battery %(number)d status updated: %(voltage)s, %(current)s"),
                {"number": battery_id + 1, "voltage": voltage_text, "current": current_text},
            )

    def _get_battery_display_rows(self) -> dict[int, tuple[str, str, str]]:
        """Return display text and voltage color for each zero-based battery ID."""
        battery_ids = self.model.get_enabled_battery_ids()
        statuses = self.model.get_battery_statuses() or {}
        if not battery_ids:
            return {0: (_("Disabled"), _("Disabled"), "gray")}
        rows = {}
        for battery_id in battery_ids:
            status = statuses.get(battery_id)
            if status is None:
                rows[battery_id] = (_("N/A"), _("N/A"), "gray")
                continue
            voltage, current = status
            rows[battery_id] = (
                _("N/A") if isnan(voltage) else f"{voltage:.2f} V",
                _("N/A") if isnan(current) else f"{current:.2f} A",
                self.model.get_battery_status_color(battery_id, voltage),
            )
        return rows

    def _schedule_next_update(self) -> None:
        """Schedule the next battery status update."""
        self._timer_id = self.after(BATTERY_UPDATE_INTERVAL_MS, self._periodic_update)

    def _periodic_update(self) -> None:
        """Periodic update callback."""
        self._update_battery_status()
        self._schedule_next_update()

    def on_activate(self) -> None:
        """
        Called when the plugin becomes active (visible).

        Starts periodic updates and refreshes battery status to ensure the display is up-to-date.
        """
        self._calibration_paused = False
        self._update_battery_status()
        # Start periodic updates if not already running
        if self._timer_id is None:
            self._schedule_next_update()
        logging_debug(_("Battery monitor plugin activated"))

    def on_deactivate(self) -> None:
        """
        Called when the plugin becomes inactive (hidden).

        Cancels the periodic update timer and stops data model monitoring to prevent resource leaks.
        Also used to pause the plugin while another tool owns the connection, so calibration is disabled:
        it would read telemetry from the shared link.
        """
        if self._timer_id:
            self.after_cancel(self._timer_id)
            self._timer_id = None
        self.model.stop_monitoring()
        self._calibration_paused = True
        self._refresh_calibration_controls()
        logging_debug(_("Battery monitor plugin deactivated"))

    def destroy(self) -> None:
        """
        Clean up the plugin and release all resources.

        Ensures any active timers are cancelled and model monitoring is stopped before the widget is destroyed.
        """
        if self._timer_id:
            self.after_cancel(self._timer_id)
            self._timer_id = None
        self.model.stop_monitoring()
        super().destroy()


def _create_battery_monitor_view(
    parent: tk.Frame | ttk.Frame,
    model: object,
    base_window: object,
) -> "BatteryMonitorView":
    """
    Factory function to create BatteryMonitorView instances.

    This function signature follows the plugin protocol which uses object types.
    The caller ensures correct types are passed (BatteryMonitorDataModel and BaseWindow).

    Args:
        parent: The parent frame
        model: The BatteryMonitorDataModel instance
        base_window: The BaseWindow instance

    Returns:
        A new BatteryMonitorView instance

    """
    # Type checker verifies correct types are provided by the caller
    return BatteryMonitorView(parent, model, base_window)  # type: ignore[arg-type]


def _create_battery_monitor_model(context: PluginModelContext) -> BatteryMonitorDataModel:
    """Create the plugin data model from registered application dependencies."""
    return BatteryMonitorDataModel(context.flight_controller, context.parameter_editor)


def register_battery_monitor_plugin() -> None:
    """Register the battery monitor plugin with the factory."""
    plugin_factory.register(PLUGIN_BATTERY_MONITOR, _create_battery_monitor_view, _create_battery_monitor_model)


class BatteryMonitorWindow(BaseWindow):  # pragma: no cover
    """
    Standalone window for the motor test GUI.

    Used for development and testing.
    """

    def __init__(self, model: BatteryMonitorDataModel) -> None:
        super().__init__()
        self.model = model  # Store model reference for tests
        self.root.title(_("AMC Battery Monitor plugin test window"))
        width = 540
        height = 400
        self.root.geometry(self.calculate_scaled_geometry(width, height))

        self.view = BatteryMonitorView(self.main_frame, model, self)
        self.view.pack(fill="both", expand=True)
        self.view.on_activate()  # Start monitoring when window opens

        self.root.protocol("WM_DELETE_WINDOW", self.on_close)

    def on_close(self) -> None:
        """Handle window close event."""
        # Attempt to stop any running tests gracefully
        self.root.destroy()


def argument_parser() -> Namespace:  # pragma: no cover
    """
    Parses command-line arguments for the script.

    This function sets up an argument parser to handle the command-line arguments for the script.
    This is just for testing the script. Production code will not call this function.

    Returns:
    argparse.Namespace: An object containing the parsed arguments.

    """
    # The rest of the file should not have access to any of these backends.
    # It must use the data_model layer instead of accessing the backends directly.
    # pylint: disable=import-outside-toplevel
    from ardupilot_methodic_configurator.backend_flightcontroller import FlightController  # noqa: PLC0415
    # pylint: enable=import-outside-toplevel

    parser = ArgumentParser(
        description=_(
            "This main is for testing and development only. Usually, the BatteryMonitorView is called from another script"
        )
    )
    parser = FlightController.add_argparse_arguments(parser)
    return add_common_arguments(parser).parse_args()


# pylint: disable=duplicate-code
def main() -> None:  # pragma: no cover
    args = argument_parser()

    state = ApplicationState(args)

    setup_logging(state)

    logging_warning(
        _("This main is for testing and development only, usually the BatteryMonitorView is called from another script")
    )

    # Initialize flight controller and filesystem
    initialize_flight_controller(state)

    try:
        data_model = BatteryMonitorDataModel(state.flight_controller)
        window = BatteryMonitorWindow(data_model)
        window.root.mainloop()

    except Exception as e:  # pylint: disable=broad-exception-caught
        logging_error("Failed to start BatteryMonitorWindow: %(error)s", {"error": e})
        # Show error to user
        showerror(_("Error"), f"Failed to start BatteryMonitorWindow: {e}")
    finally:
        if state.flight_controller:
            state.flight_controller.disconnect()  # Disconnect from the flight controller


if __name__ == "__main__":  # pragma: no cover
    main()
