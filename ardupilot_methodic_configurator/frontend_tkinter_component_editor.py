#!/usr/bin/env python3

"""
Data-dependent part of the component editor GUI.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2024-2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

import tkinter as tk
from argparse import ArgumentParser, Namespace
from collections.abc import Callable

# from logging import debug as logging_debug
# from logging import info as logging_info
from logging import basicConfig as logging_basicConfig
from tkinter import ttk

from ardupilot_methodic_configurator import _, __version__
from ardupilot_methodic_configurator.backend_filesystem import LocalFilesystem
from ardupilot_methodic_configurator.common_arguments import add_common_arguments
from ardupilot_methodic_configurator.data_model_vehicle_components_base import ComponentPath
from ardupilot_methodic_configurator.data_model_vehicle_components_validation import (
    BATTERY_CELL_VOLTAGE_PATHS,
    ESC_CONTROL_PROTOCOL_PATH,
    ESC_CONTROL_TYPE_PATH,
    ESC_TELEMETRY_PROTOCOL_PATH,
    ESC_TELEMETRY_TYPE_PATH,
    FC_CONNECTION_TYPE_PATHS,
    get_connection_type_tuples_with_labels,
)
from ardupilot_methodic_configurator.frontend_tkinter_component_editor_base import ComponentEditorWindowBase, EntryWidget
from ardupilot_methodic_configurator.frontend_tkinter_pair_tuple_combobox import PairTupleCombobox

# from ardupilot_methodic_configurator.frontend_tkinter_show import show_tooltip
from ardupilot_methodic_configurator.frontend_tkinter_show import show_error_message, show_warning_message
from ardupilot_methodic_configurator.macos_utilities import is_macos_sequoia_or_older


def argument_parser() -> Namespace:
    """
    Parses command-line arguments for the script.

    This function sets up an argument parser to handle the command-line arguments for the script.

    Returns:
    argparse.Namespace: An object containing the parsed arguments.

    """
    # pylint: disable=duplicate-code
    parser = ArgumentParser(
        description=_(
            "A GUI for editing JSON files that contain vehicle component configurations. "
            "Not to be used directly, but through the main ArduPilot methodic configurator script."
        )
    )
    parser = LocalFilesystem.add_argparse_arguments(parser)
    return add_common_arguments(parser).parse_args()
    # pylint: enable=duplicate-code


class ComponentEditorWindow(ComponentEditorWindowBase):
    """Validates the user input and handles user interactions for editing component configurations."""

    def __init__(
        self,
        version: str,
        local_filesystem: LocalFilesystem,
        fc_parameters: dict[str, float],
        embedded_parent_frame: tk.Widget | None = None,
        on_component_change: Callable[..., None] | None = None,
    ) -> None:
        ComponentEditorWindowBase.__init__(
            self,
            version,
            local_filesystem,
            fc_parameters,
            embedded_parent_frame=embedded_parent_frame,
            on_component_change=on_component_change,
        )
        # when only read from file and no FC is connected
        mcu = self.data_model.get_component_value(("Flight Controller", "Specifications", "MCU Series"))
        if mcu and isinstance(mcu, str):
            self.set_mcu_series(mcu)

    def set_vehicle_type_and_version(self, vehicle_type: str, version: str) -> None:
        """Set the vehicle type and version in the data model."""
        # Update UI if widgets exist
        self.set_component_value_and_update_ui(("Flight Controller", "Firmware", "Type"), vehicle_type)
        if version:
            self.set_component_value_and_update_ui(("Flight Controller", "Firmware", "Version"), version)

    def set_fc_manufacturer(self, manufacturer: str) -> None:
        """Set the flight controller manufacturer if it's valid."""
        # Update UI if widget exists
        if self.data_model.is_fc_manufacturer_valid(manufacturer):
            self.set_component_value_and_update_ui(("Flight Controller", "Product", "Manufacturer"), manufacturer)

    def set_fc_model(self, model: str) -> None:
        """Set the flight controller model if it's valid."""
        # Update UI if widget exists
        if self.data_model.is_fc_model_valid(model):
            self.set_component_value_and_update_ui(("Flight Controller", "Product", "Model"), model)

    def set_mcu_series(self, mcu: str) -> None:
        """Set the MCU series in the data model."""
        # Update UI if widget exists
        if mcu:
            self.set_component_value_and_update_ui(("Flight Controller", "Specifications", "MCU Series"), mcu)
            if mcu.upper() in ("STM32F4XX", "STM32F7XX", "STM32H7XX"):
                self.data_model.schema.modify_schema_for_mcu_series(is_optional=True)

    def populate_frames(self) -> None:
        """Populate frames and then apply initial mirror state for ESC->FC Telemetry comboboxes."""
        super().populate_frames()
        self._set_esc_telemetry_combobox_mirror_state()

    def update_component_protocol_combobox_entries(self, component_path: ComponentPath, connection_type: str) -> str:
        """Updates the Protocol combobox entries based on the selected component connection Type."""
        self.data_model.set_component_value(component_path, connection_type)

        # when the connection Type changes, we need to update the Protocol combobox entries
        protocol_path: ComponentPath = (component_path[0], component_path[1], "Protocol")
        err_msg = self.update_protocol_combobox_entries(
            self.data_model.get_combobox_values_for_path(protocol_path), protocol_path
        )

        if component_path == ESC_CONTROL_TYPE_PATH:
            err_msg += self._refresh_esc_telemetry()

        return err_msg

    def _set_esc_telemetry_combobox_mirror_state(self) -> None:
        """Disable telemetry controls whose values follow the ESC control connection."""
        for path in (ESC_TELEMETRY_TYPE_PATH, ESC_TELEMETRY_PROTOCOL_PATH):
            widget = self.entry_widgets.get(path)
            if isinstance(widget, PairTupleCombobox):
                widget.configure(state="normal" if self.data_model.is_component_field_editable(path) else "disabled")

    def _refresh_esc_telemetry(self) -> str:
        """Apply the model's ESC cascade and render the resulting choices and selections."""
        self.data_model.reconcile_esc_telemetry()
        errors = []
        for path in (ESC_TELEMETRY_TYPE_PATH, ESC_TELEMETRY_PROTOCOL_PATH):
            widget = self.entry_widgets.get(path)
            if not isinstance(widget, PairTupleCombobox):
                continue
            choices = self.data_model.get_combobox_values_for_path(path)
            value = str(self.data_model.get_component_value(path) or "")
            entries = (
                get_connection_type_tuples_with_labels(choices)
                if path == ESC_TELEMETRY_TYPE_PATH
                else [(choice, choice) for choice in choices]
            )
            self.set_combobox_entries_preserving_width(widget, entries, value if value in choices else None)
            if value and value not in choices:
                message = _(
                    "On {component} the selected\nprotocol '{current_selection}' "
                    "is not available for the selected connection Type."
                ).format(component=" > ".join(path), current_selection=value)
                errors.append(message)
                show_error_message(_("Error"), message)
                widget.configure(style="comb_input_invalid.TCombobox")
            if not is_macos_sequoia_or_older():
                widget.update_idletasks()

        self._set_esc_telemetry_combobox_mirror_state()
        return "\n".join(errors)

    def _on_esc_fc_protocol_changed(self, new_protocol: str) -> None:
        """Store the selected control protocol before refreshing its dependent widgets."""
        self.data_model.set_component_value(ESC_CONTROL_PROTOCOL_PATH, new_protocol)
        self._refresh_esc_telemetry()

    def update_protocol_combobox_entries(self, protocols: tuple[str, ...], protocol_path: ComponentPath) -> str:  # pylint: disable=too-many-branches
        err_msg = ""
        if protocol_path in self.entry_widgets:
            protocol_combobox = self.entry_widgets[protocol_path]
            # Only update if this is actually a PairTupleCombobox (protocol comboboxes should be)
            if isinstance(protocol_combobox, PairTupleCombobox):
                # Rebuild the (key, display) pairs for PairTupleCombobox
                if protocol_path == ("ESC", "ESC->FC Telemetry", "Type"):
                    protocol_tuples = get_connection_type_tuples_with_labels(protocols)
                else:
                    protocol_tuples = [(p, p) for p in protocols]
                # Get current selection and validate it against new protocols
                current_selection = protocol_combobox.get_selected_key()
                if not current_selection and protocol_path[0] == "Rangefinder":
                    # An emptied field still has its saved sensor, which must fit the new connection too
                    saved_sensor = str(self.data_model.get_component_value(protocol_path) or "None")
                    current_selection = saved_sensor if saved_sensor != "None" else None
                if len(protocols) == 1 and not current_selection:
                    current_selection = protocols[0]
                    self.data_model.set_component_value(protocol_path, current_selection)
                if current_selection and current_selection not in protocols:
                    if len(protocols) == 1:
                        # Only one option available — auto-select it silently
                        current_selection = protocols[0]
                        self.data_model.set_component_value(protocol_path, current_selection)
                    else:
                        # Current selection is not valid for new protocols, clear it
                        invalid_selection = current_selection
                        current_selection = None
                        # A sensor that does not fit the new connection must not be saved with it
                        if "None" in protocols or protocol_path[0] == "Rangefinder":
                            self.data_model.set_component_value(protocol_path, "None")
                        component: str = " > ".join(protocol_path)
                        err_msg = _(
                            "On {component} the selected\nprotocol '{invalid_selection}' "
                            "is not available for the selected connection Type."
                        )
                        err_msg = err_msg.format(component=component, invalid_selection=invalid_selection)

                # Keep ESC->FC Telemetry combobox width stable while repopulating choices.
                if protocol_path in (
                    ("ESC", "ESC->FC Telemetry", "Type"),
                    ("ESC", "ESC->FC Telemetry", "Protocol"),
                ):
                    self.set_combobox_entries_preserving_width(protocol_combobox, protocol_tuples, current_selection)
                else:
                    protocol_combobox.set_entries_tuple(protocol_tuples, current_selection)

                if err_msg:
                    show_error_message(_("Error"), err_msg)
                    protocol_combobox.configure(style="comb_input_invalid.TCombobox")
                if not is_macos_sequoia_or_older():
                    protocol_combobox.update_idletasks()  # re-draw the combobox ASAP
        return err_msg

    def update_cell_voltage_limits_entries(self, component_path: ComponentPath, chemistry: str) -> str:
        """
        Updates the cell voltage limits entries based on the selected battery chemistry.

        This method updates the max, low, and crit voltages for the battery based on the selected chemistry.
        """
        if self.data_model.get_component_value(component_path) == chemistry:
            return ""

        show_warning_message(
            _("Warning"),
            _(
                "Will update the cell voltage limits to the recommended\n"
                "values for {chemistry} chemistry.\n"
                "This will overwrite any custom values you may have set."
            ).format(chemistry=chemistry),
        )

        # this will trigger the data_model to update the voltages for the selected chemistry
        self.data_model.set_component_value(component_path, chemistry)

        err_msg = ""
        if component_path in self.entry_widgets:
            for voltage_path in BATTERY_CELL_VOLTAGE_PATHS:
                voltage_entry = self.entry_widgets[voltage_path]
                value = self.data_model.get_component_value(voltage_path)
                if value is not None:
                    voltage_entry.delete(0, tk.END)
                    voltage_entry.insert(0, str(value))
                    voltage_entry.configure(style="entry_input_valid.TEntry")
                else:
                    err_msg += _("No valid value found for {voltage_path} with chemistry {chemistry}.\n").format(
                        voltage_path=voltage_path, chemistry=chemistry
                    )
        return err_msg

    def add_entry_or_combobox(
        self, value: str | float, entry_frame: ttk.Frame, _path: ComponentPath, is_optional: bool = False
    ) -> EntryWidget:
        path = _path  # _path is used in the signature to not violate the Liskov Substitution Principle according to ty

        # Get combobox values from data model
        combobox_values = self.data_model.get_combobox_values_for_path(path)

        # Determine foreground color based on is_optional flag
        fg_color = "gray" if is_optional else "black"

        def on_validate_combobox(event: tk.Event) -> bool:
            return self._validate_combobox(event, path)

        if combobox_values:
            # Convert all combobox values to tuples for PairTupleCombobox
            # For FC Connection Type paths, add bus labels; for others, use value as both key and display
            if path in FC_CONNECTION_TYPE_PATHS:
                combobox_tuples = get_connection_type_tuples_with_labels(combobox_values)
            else:
                combobox_tuples = [(val, val) for val in combobox_values]

            # Always use PairTupleCombobox for consistency and simplicity
            cb = PairTupleCombobox(
                entry_frame,
                combobox_tuples,
                str(value) if value else None,
                f"{' > '.join(path)}",
            )
            cb.config(foreground=fg_color)
            cb.config(width=20)

            cb.bind("<FocusOut>", on_validate_combobox)
            cb.bind("<KeyRelease>", on_validate_combobox)
            cb.bind("<Return>", on_validate_combobox)
            cb.bind("<ButtonRelease>", on_validate_combobox)

            if path in FC_CONNECTION_TYPE_PATHS:
                # immediate update of Protocol combobox choices after changing connection Type selection
                cb.bind(
                    "<<ComboboxSelected>>",
                    lambda _event: self.update_component_protocol_combobox_entries(path, cb.get_selected_key() or ""),
                )

            # When FC->ESC Connection Protocol changes on a SERIAL/CAN connection, mirror it to
            # ESC->FC Telemetry Protocol and keep it mirrored; on PWM it stays user-selectable.
            if path == ("ESC", "FC->ESC Connection", "Protocol"):
                cb.bind(
                    "<<ComboboxSelected>>",
                    lambda _event: self._on_esc_fc_protocol_changed(cb.get_selected_key() or ""),
                    add="+",
                )

            # When battery chemistry changes, the max, low and crit voltages will change to the
            # recommended values for the new chemistry, so we need to update the UI
            if path == ("Battery", "Specifications", "Chemistry"):
                cb.bind(
                    "<<ComboboxSelected>>",
                    lambda _event: self.update_cell_voltage_limits_entries(path, cb.get_selected_key() or ""),
                )

            return cb

        entry = ttk.Entry(entry_frame, foreground=fg_color)

        def on_validate_entry_limits_ui(event: tk.Event) -> bool:
            return self._validate_entry_limits_ui(event, entry, path)

        entry.bind("<FocusOut>", on_validate_entry_limits_ui)
        entry.bind("<KeyRelease>", on_validate_entry_limits_ui)
        entry.bind("<Return>", on_validate_entry_limits_ui)
        entry.insert(0, str(value))
        return entry

    def _validate_combobox(self, event: tk.Event, path: ComponentPath) -> bool:
        """Validates the value of a PairTupleCombobox."""
        combobox = event.widget  # Get the combobox widget that triggered the event
        if not isinstance(combobox, PairTupleCombobox):
            return False

        # Get the selected key (internal value)
        value = combobox.get_selected_key() or ""

        # Get allowed values from list_keys
        allowed_values = combobox.list_keys

        # Events that should trigger data model update (when value is valid)
        should_update_data_model = event.type in {
            tk.EventType.FocusOut,
            tk.EventType.KeyPress,  # Return key
            tk.EventType.KeyRelease,  # Key release events
            tk.EventType.ButtonRelease,  # Mouse click on dropdown item
        }

        if should_update_data_model and value in allowed_values:
            if str(self.data_model.get_component_value(path)) != value:
                if path == ("Rangefinder", "FC Connection", "Type"):
                    # A typed connection does not generate <<ComboboxSelected>>, but the sensor must fit it too
                    self.update_component_protocol_combobox_entries(path, value)
                else:
                    self.data_model.set_component_value(path, value)
            self._trigger_change_callback()

        if value not in allowed_values:
            if (  # this is complicated because we only want to issue error messages in particular cases
                (event.type == tk.EventType.FocusOut and getattr(combobox, "dropdown_is_open", False))  # FocusOut events
                or event.type == tk.EventType.KeyPress  # KeyPress event (Return key)
            ):
                paths_str = ">".join(list(path))
                allowed_str = ", ".join(allowed_values)
                error_msg = _("Invalid value '{value}' for {paths_str}\nAllowed values are: {allowed_str}")
                show_error_message(_("Error"), error_msg.format(value=value, paths_str=paths_str, allowed_str=allowed_str))

            combobox.configure(style="comb_input_invalid.TCombobox")
            return False

        combobox.configure(style="comb_input_valid.TCombobox")
        return True

    def _validate_entry_limits_ui(self, event: tk.Event | None, entry: ttk.Entry, path: ComponentPath) -> bool:
        """UI wrapper for entry limits validation."""
        is_focusout_event = event and event.type in {
            tk.EventType.FocusOut,
            tk.EventType.KeyPress,  # Return key generates KeyPress event
        }
        value = entry.get()

        error_msg, corrected_value = self.data_model.validate_entry_limits(value, path)

        if error_msg:
            if is_focusout_event:
                if corrected_value is not None:
                    entry.delete(0, tk.END)
                    entry.insert(0, str(corrected_value))
                paths_str = ">".join(list(path))
                error_msg = _("Invalid value '{value}' for {paths_str}\n{error_msg}").format(
                    value=value, paths_str=paths_str, error_msg=error_msg
                )
                show_error_message(_("Error"), error_msg)
            entry.configure(style="entry_input_invalid.TEntry")
            return False

        if is_focusout_event:
            if str(self.data_model.get_component_value(path)) != value:
                self.data_model.set_component_value(path, value)
            self._trigger_change_callback()
        entry.configure(style="entry_input_valid.TEntry")
        return True


# pylint: disable=duplicate-code
if __name__ == "__main__":  # pragma: no cover
    args = argument_parser()

    logging_basicConfig(level=args.loglevel, format="%(asctime)s - %(levelname)s - %(message)s")

    filesystem = LocalFilesystem(
        args.vehicle_dir, args.vehicle_type, "", args.allow_editing_template_files, args.save_component_to_system_templates
    )
    component_editor_window = ComponentEditorWindow(__version__, filesystem, {})

    # The window schedules its own destruction when the vehicle directory has no valid component data
    if hasattr(component_editor_window, "scroll_frame"):
        component_editor_window.populate_frames()
        component_editor_window.validate_data_and_highlight_errors_in_red()

        component_editor_window.root.mainloop()
# pylint: enable=duplicate-code
