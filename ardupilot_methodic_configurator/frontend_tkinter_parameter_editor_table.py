"""
Parameter editor table GUI using the "Ardupilot Parameter data model".

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2024-2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

import tkinter as tk
from collections.abc import Callable, Collection
from dataclasses import dataclass, field
from logging import critical as logging_critical
from logging import debug as logging_debug
from logging import exception as logging_exception
from logging import info as logging_info
from platform import system as platform_system
from sys import exit as sys_exit
from sys import platform as sys_platform
from tkinter import ttk
from typing import Protocol

from ardupilot_methodic_configurator import _
from ardupilot_methodic_configurator.data_model_ardupilot_parameter import ArduPilotParameter, BitmaskHelper
from ardupilot_methodic_configurator.data_model_par_dict import ParDict
from ardupilot_methodic_configurator.data_model_parameter_compare_and_upload import (
    selected_external_parameters,
    unselected_manual_edits,
)
from ardupilot_methodic_configurator.data_model_parameter_editor import (
    InvalidParameterNameError,
    OperationNotPossibleError,
    ParameterEditor,
    ParameterValueUpdateResult,
    ParameterValueUpdateStatus,
)
from ardupilot_methodic_configurator.data_model_upload_selection import UploadSelection
from ardupilot_methodic_configurator.frontend_tkinter_base_window import (
    BaseWindow,
    ask_yesno_popup,
    show_error_popup,
    show_info_popup,
    show_warning_popup,
)
from ardupilot_methodic_configurator.frontend_tkinter_pair_tuple_combobox import (
    PairTupleCombobox,
    setup_combobox_mousewheel_handling,
)
from ardupilot_methodic_configurator.frontend_tkinter_rich_text import get_widget_font_family_and_size
from ardupilot_methodic_configurator.frontend_tkinter_scroll_frame import ScrollFrame
from ardupilot_methodic_configurator.frontend_tkinter_show import show_tooltip, show_tooltip_lazily
from ardupilot_methodic_configurator.frontend_tkinter_usage_popup_window import UsagePopupWindow
from ardupilot_methodic_configurator.frontend_tkinter_usage_popup_windows import (  # pylint: disable=cyclic-import
    display_bitmask_parameters_editor_usage_popup,
)
from ardupilot_methodic_configurator.macos_utilities import is_macos_sequoia_or_older

NEW_VALUE_WIDGET_WIDTH = 9
NEW_VALUE_DIFFERENT_STR = "\u2260" if platform_system() == "Windows" else "!="
_CHANGE_REASON_PASTE_TAG = "AMCChangeReasonPaste"

# pylint: disable=too-many-lines


def _normalize_change_reason(entry: ttk.Entry) -> str:
    """Keep the reason on one line while preserving the caret position."""
    text = entry.get()
    normalized = text.replace("\r\n", " ").replace("\r", " ").replace("\n", " ")
    if normalized != text:
        # Use Tcl character offsets, which can differ from Python offsets for emoji.
        prefix = str(entry.tk.call("string", "range", text, 0, entry.index(tk.INSERT) - 1))
        normalized_prefix = prefix.replace("\r\n", " ").replace("\r", " ").replace("\n", " ")
        caret = int(entry.tk.call("string", "length", normalized_prefix))
        entry.delete(0, tk.END)
        entry.insert(0, normalized)
        entry.icursor(caret)
    return normalized


def _on_change_reason_paste(event: tk.Event) -> None:
    """Normalize the text just inserted by the native entry binding."""
    if isinstance(event.widget, ttk.Entry):
        _normalize_change_reason(event.widget)


@dataclass
class ParameterEditorTableDialogs:
    """Bundle of dialog callbacks so tests can stub them easily."""

    show_error: Callable[[str, str], None] = show_error_popup
    show_info: Callable[[str, str], None] = show_info_popup
    ask_yes_no: Callable[[str, str], bool] = ask_yesno_popup


@dataclass
class ParameterTableOptions:  # pylint: disable=too-many-instance-attributes
    """Configure which editor-specific controls are present in a parameter table."""

    show_parameter_actions: bool = True
    show_upload_column: bool | None = None
    show_manual_override_column: bool = True
    show_change_reason_column: bool = True
    values_editable: bool = True
    skip_when_no_differences: bool = True
    manual_override_for_all_parameters: bool = False
    manually_editable_parameters: set[str] = field(default_factory=set)
    render_batch_size: int | None = None
    defer_tooltips: bool = True
    render_complete_callback: Callable[[], None] | None = None


class ParameterEditorTableHost(Protocol):
    """The parent-window operations used by a parameter table."""

    gui_complexity: str

    def repopulate_parameter_table(self) -> None: ...

    def on_skip_click(self) -> None: ...


class ParameterEditorTable(ScrollFrame):  # pylint: disable=too-many-ancestors,too-many-instance-attributes
    """
    A class to manage and display the parameter editor table within the GUI.

    This class inherits from ScrollFrame and is responsible for creating,
    managing, and updating the table that displays parameters for editing.
    It uses the ArduPilotParameter domain model to handle parameter operations.
    """

    def __init__(  # pylint: disable=too-many-arguments,too-many-positional-arguments
        self,
        master: tk.Misc,
        parameter_editor: ParameterEditor,
        parameter_editor_window: ParameterEditorTableHost,
        dialogs: ParameterEditorTableDialogs | None = None,
        options: ParameterTableOptions | None = None,
        parameters: dict[str, ArduPilotParameter] | None = None,
    ) -> None:
        super().__init__(master)
        self.main_frame = master
        self.parameter_editor = parameter_editor
        self.parameter_editor_window = parameter_editor_window  # the parent window that contains this table
        self.upload_checkbutton_var: dict[str, tk.BooleanVar] = {}
        self.upload_selection = UploadSelection() if parameters is not None else parameter_editor.upload_selection
        self._dialogs = dialogs or ParameterEditorTableDialogs()
        self.options = options or ParameterTableOptions()
        self.parameters = parameters
        self._show_only_differences = False
        self._new_value_widgets: dict[str, PairTupleCombobox | ttk.Entry] = {}
        self._value_is_different_labels: dict[str, ttk.Label] = {}
        self._table_render_generation = 0
        self._reserved_table_rows = 0
        self._open_bitmask_editors = 0

        # Track last return values to prevent duplicate event processing
        self._last_return_values: dict[tk.Misc, str] = {}
        self._pending_scroll_to_bottom = False

        style = ttk.Style()
        style.configure("narrow.TButton", padding=0, width=4, border=(0, 0, 0, 0))

    @property
    def bitmask_editor_open(self) -> bool:
        """Whether a bitmask dialog still holds references to this table's rows."""
        return self._open_bitmask_editors > 0

    def _get_parent_root(self) -> tk.Tk | None:
        """Return the closest tk.Tk ancestor if available."""
        widget: tk.Misc | None = self.main_frame
        while widget is not None and not isinstance(widget, tk.Tk):
            widget = widget.master
        return widget if isinstance(widget, tk.Tk) else None

    def _show_tooltip(self, widget: tk.Widget, text: str) -> None:
        """Bind tooltips lazily when rendering parameter tables."""
        if getattr(self, "options", None) is None or self.options.defer_tooltips:
            show_tooltip_lazily(widget, text)
        else:
            show_tooltip(widget, text)

    def _get_parent_toplevel(self) -> tk.Tk | tk.Toplevel:
        """Return the closest Tk or Toplevel ancestor for centering dialogs."""
        widget: tk.Misc | None = self.main_frame
        while widget is not None and not isinstance(widget, (tk.Tk, tk.Toplevel)):
            widget = widget.master
        if isinstance(widget, (tk.Tk, tk.Toplevel)):
            return widget
        ancestor = self.main_frame.winfo_toplevel()
        if isinstance(ancestor, (tk.Tk, tk.Toplevel)):
            return ancestor
        msg = "Could not resolve parent toplevel window"
        raise RuntimeError(msg)

    def _should_show_upload_column(self, gui_complexity: str | None = None) -> bool:
        """
        Determine if the upload column should be shown based on UI complexity.

        Args:
            gui_complexity: UI complexity level. If None, uses self.parameter_editor.gui_complexity

        Returns:
            True if upload column should be shown, False otherwise

        """
        if self.options.show_upload_column is not None:
            return self.options.show_upload_column
        if gui_complexity is None:
            gui_complexity = self.parameter_editor_window.gui_complexity
        return gui_complexity != "simple"

    def _create_headers_and_tooltips(self, show_upload_column: bool) -> tuple[tuple[str, ...], tuple[str, ...]]:
        """Create table headers and tooltips dynamically based on UI complexity."""
        base_headers = []
        base_tooltips = []
        if self.options.show_parameter_actions:
            base_headers.append(_("-/+"))
            base_tooltips.append(_("Delete or add a parameter"))

        base_headers.extend(
            [
                _("Parameter"),
                _("Current Value"),
                NEW_VALUE_DIFFERENT_STR,
                _("New Value"),
                _("Unit"),
            ]
        )

        base_tooltips.extend(
            [
                _("Parameter name must be ^[A-Z][A-Z_0-9]* and at most 16 characters long"),
                _("Current value on the flight controller"),
                _("Is the new value different from the current FC value?"),
                _("New value from the above selected intermediate parameter file")
                if self.options.show_parameter_actions
                else _("Parameter value to upload to the flight controller"),
                _("Parameter Unit"),
            ]
        )

        change_reason_tooltip = (
            _("Reason why respective parameter changed.")
            + "\n\n"
            + _("Documenting change reasons is crucial because it:")
            + "\n"
            + _(" * Promotes thoughtful decisions over impulsive changes")
            + "\n"
            + _(" * Provides documentation for vehicle certification requirements")
            + "\n"
            + _(" * Enables validation or suggestions from team members or AI tools")
            + "\n"
            + _(" * Preserves your reasoning for future reference or troubleshooting")
        )

        if show_upload_column:
            base_headers.append(_("Upload"))
            base_tooltips.append(
                _("When selected, upload the new value to the flight controller")
                + "\n"
                + _("Click this header to deselect all upload checkboxes; click again to select all.")
            )

        if self.options.show_manual_override_column:
            base_headers.append(_("Manual"))
            base_tooltips.append(
                _("When checked, allows this parameter value to be edited before upload.\n")
                + _("When unchecked, restores the value loaded from the file.")
                if self.options.manual_override_for_all_parameters
                else _("When checked, allows manual editing of this forced or derived parameter.\n")
                + _("When unchecked, reverts to the forced or derived value.")
            )

        if self.options.show_change_reason_column:
            base_headers.append(_("Why are you changing this parameter?"))
            base_tooltips.append(change_reason_tooltip)

        return tuple(base_headers), tuple(base_tooltips)

    def repopulate_table(self, show_only_differences: bool, gui_complexity: str) -> None:
        self._show_only_differences = show_only_differences
        for widget in self.view_port.winfo_children():
            widget.destroy()
        for row in range(1, self._reserved_table_rows + 1):
            self.view_port.grid_rowconfigure(row, minsize=0)
        self._reserved_table_rows = 0
        # Clear the last return values tracking dictionary when repopulating
        self._last_return_values.clear()
        scroll_to_bottom = self._pending_scroll_to_bottom
        self._pending_scroll_to_bottom = False

        # Check if upload column should be shown based on UI complexity
        show_upload_column = self._should_show_upload_column(gui_complexity)

        # Create labels for table headers
        headers, tooltips = self._create_headers_and_tooltips(show_upload_column)

        for i, header in enumerate(headers):
            label = ttk.Label(self.view_port, text=header)
            if show_upload_column and i == 5 + int(self.options.show_parameter_actions):
                label.configure(cursor="hand2", takefocus=True)
                label.bind(
                    "<ButtonPress>",
                    lambda event: self._toggle_all_upload_checkbuttons(event) if event.num == 1 else None,
                    add="+",
                )
                label.bind("<Return>", self._toggle_all_upload_checkbuttons)
                label.bind("<space>", self._toggle_all_upload_checkbuttons)
            label.grid(row=0, column=i, sticky="ew")  # Use sticky="ew" to make the label stretch horizontally
            self._show_tooltip(label, tooltips[i])

        self.upload_checkbutton_var = {}
        self._new_value_widgets = {}

        parameters = self.parameters if self.parameters is not None else self.parameter_editor.current_step_parameters
        if show_only_differences:
            # Filter to show only different parameters
            different_params = (
                self.parameter_editor.get_different_parameters()
                if self.parameters is None
                else {
                    name: param for name, param in parameters.items() if param.is_different_from_fc or not param.has_fc_value
                }
            )
            self._render_table(different_params, self.parameter_editor_window.gui_complexity, scroll_to_bottom)
            if not different_params and self.options.skip_when_no_differences:
                info_msg = _("No different parameters found in {selected_file}. Skipping...").format(
                    selected_file=self.parameter_editor.current_file
                )
                logging_info(info_msg)
                self._dialogs.show_info(_("ArduPilot methodic configurator"), info_msg)
                self.parameter_editor_window.on_skip_click()
                return
        else:
            self._render_table(parameters, self.parameter_editor_window.gui_complexity, scroll_to_bottom)

    def show_parameter_presence_check_in_progress(self) -> None:
        """Replace stale rows while direct parameter reads are in progress."""
        self._table_render_generation += 1
        self.upload_checkbutton_var.clear()
        self._new_value_widgets.clear()
        self._last_return_values.clear()
        for widget in self.view_port.winfo_children():
            widget.destroy()
        ttk.Label(self.view_port, text=_("Checking flight-controller parameter availability...")).grid(
            row=0, column=0, sticky="w", padx=4, pady=4
        )

    def _render_table(self, params: dict[str, ArduPilotParameter], gui_complexity: str, scroll_to_bottom: bool) -> None:
        """Render immediately or in UI-friendly batches according to the table options."""
        if self.options.render_batch_size is None:
            self._update_table(params, gui_complexity)
            self._apply_scroll_position(scroll_to_bottom)
            self._notify_render_complete()
            return
        self._update_table_in_batches(params, gui_complexity, scroll_to_bottom)

    def _notify_render_complete(self) -> None:
        """Notify an embedding view that every table row is ready for interaction."""
        if self.options.render_complete_callback is not None:
            self.options.render_complete_callback()

    def _apply_scroll_position(self, scroll_to_bottom: bool) -> None:
        """Apply the requested scroll position to the canvas."""
        self.scroll_to_position(1.0 if scroll_to_bottom else 0.0)

    def scroll_to_position(self, position: float) -> None:
        """Scroll after the canvas geometry has settled."""

        def scroll() -> None:
            self.canvas.yview_moveto(position)

        if is_macos_sequoia_or_older():
            # Row geometry and the canvas scroll region settle in successive
            # idle passes. Cancel deferred scrolling if the table is closed.
            BaseWindow._run_when_idle(  # noqa: SLF001 # pylint: disable=protected-access
                self,
                lambda: BaseWindow._run_when_idle(self, scroll),  # noqa: SLF001 # pylint: disable=protected-access
            )
        else:
            self.update_idletasks()
            scroll()

    def _update_table(self, params: dict[str, ArduPilotParameter], gui_complexity: str) -> None:
        """Update the parameter table with the given parameters."""
        current_param_name: str = ""
        show_upload_column = self._should_show_upload_column(gui_complexity)

        should_try_to_display_bitmask_parameter_editor_usage = False
        try:
            for i, (param_name, param) in enumerate(params.items(), 1):
                current_param_name = param_name

                row_widgets: list[tk.Widget] = self._create_column_widgets(param_name, param, show_upload_column)
                should_display_bitmask_usage = (
                    param.is_editable and param.is_bitmask
                    if self.parameters is not None
                    else self.parameter_editor.should_display_bitmask_parameter_editor_usage(param_name)
                )
                if should_display_bitmask_usage:
                    should_try_to_display_bitmask_parameter_editor_usage = True
                self._grid_column_widgets(row_widgets, i, show_upload_column)
                if i % 20 == 0 and not is_macos_sequoia_or_older():
                    self.view_port.update_idletasks()

            if self.options.show_parameter_actions:
                # Add the "Add" button at the bottom of the table
                add_button = ttk.Button(self.view_port, text=_("Add"), style="narrow.TButton", command=self._on_parameter_add)
                tooltip_msg = _("Add a parameter to the {self.parameter_editor.current_file} file")
                self._show_tooltip(add_button, tooltip_msg.format(**locals()))
                add_button.grid(row=len(params) + 2, column=0, sticky="w", padx=0)

        except KeyError as e:
            logging_critical(
                _("Parameter %s not found in the %s file: %s"),
                current_param_name,
                self.parameter_editor.current_file,
                e,
                exc_info=True,
            )
            sys_exit(1)

        self._configure_table_columns(show_upload_column)
        parent_root = self._get_parent_root()
        if (
            parent_root
            and should_try_to_display_bitmask_parameter_editor_usage
            and UsagePopupWindow.should_display("bitmask_parameter_editor")
        ):
            display_bitmask_parameters_editor_usage_popup(parent_root)

    def _update_table_in_batches(
        self, params: dict[str, ArduPilotParameter], gui_complexity: str, scroll_to_bottom: bool
    ) -> None:
        """Render rows in idle-time batches so a large external file stays responsive."""
        batch_size = self.options.render_batch_size
        if batch_size is None or batch_size < 1:
            msg = "render_batch_size must be a positive integer"
            raise ValueError(msg)

        self._table_render_generation += 1
        render_generation = self._table_render_generation
        parameter_items = tuple(params.items())
        show_upload_column = self._should_show_upload_column(gui_complexity)
        should_try_to_display_bitmask_parameter_editor_usage = False

        # Reserve the expected rows before creating their widgets so the scrollbar
        # reflects the complete file while Tk processes the batches.
        for row in range(1, len(parameter_items) + 1):
            self.view_port.grid_rowconfigure(row, minsize=20)
        self._reserved_table_rows = len(parameter_items)
        if not is_macos_sequoia_or_older():
            self.view_port.update_idletasks()

        def render_batch(start: int) -> None:
            nonlocal should_try_to_display_bitmask_parameter_editor_usage
            if render_generation != self._table_render_generation:
                return
            end = min(start + batch_size, len(parameter_items))
            current_param_name = ""
            try:
                for row, (param_name, param) in enumerate(parameter_items[start:end], start + 1):
                    current_param_name = param_name
                    row_widgets = self._create_column_widgets(param_name, param, show_upload_column)
                    should_display_bitmask_usage = (
                        param.is_editable and param.is_bitmask
                        if self.parameters is not None
                        else self.parameter_editor.should_display_bitmask_parameter_editor_usage(param_name)
                    )
                    should_try_to_display_bitmask_parameter_editor_usage |= should_display_bitmask_usage
                    self._grid_column_widgets(row_widgets, row, show_upload_column)
            except KeyError as exc:
                logging_critical(
                    _("Parameter %s not found in the %s file: %s"),
                    current_param_name,
                    self.parameter_editor.current_file,
                    exc,
                    exc_info=True,
                )
                sys_exit(1)

            if end < len(parameter_items):
                self.after_idle(lambda: render_batch(end))
                return

            if self.options.show_parameter_actions:
                add_button = ttk.Button(self.view_port, text=_("Add"), style="narrow.TButton", command=self._on_parameter_add)
                tooltip_msg = _("Add a parameter to the {self.parameter_editor.current_file} file")
                self._show_tooltip(add_button, tooltip_msg.format(**locals()))
                add_button.grid(row=len(params) + 2, column=0, sticky="w", padx=0)

            self._configure_table_columns(show_upload_column)
            parent_root = self._get_parent_root()
            if (
                parent_root
                and should_try_to_display_bitmask_parameter_editor_usage
                and UsagePopupWindow.should_display("bitmask_parameter_editor")
            ):
                display_bitmask_parameters_editor_usage_popup(parent_root)
            self._apply_scroll_position(scroll_to_bottom)
            self._notify_render_complete()

        render_batch(0)

    def _create_column_widgets(self, param_name: str, param: ArduPilotParameter, show_upload_column: bool) -> list[tk.Widget]:
        """Create all column widgets for a parameter row."""
        row_widgets: list[tk.Widget] = []
        change_reason_widget = self._create_change_reason_entry(param) if self.options.show_change_reason_column else None
        value_is_different_label = self._create_value_different_label(param)
        if self.options.show_parameter_actions:
            row_widgets.append(self._create_delete_button(param_name))
        row_widgets.append(self._create_parameter_name(param))
        row_widgets.append(self._create_flightcontroller_value(param))
        row_widgets.append(value_is_different_label)
        self._value_is_different_labels[param_name] = value_is_different_label
        # update the change reason tooltip when the new value changes
        new_value_widget = self._create_new_value_entry(param, change_reason_widget, value_is_different_label)
        self._new_value_widgets[param_name] = new_value_widget
        row_widgets.append(new_value_widget)
        row_widgets.append(self._create_unit_label(param))

        if show_upload_column:
            row_widgets.append(self._create_upload_checkbutton(param_name))

        if self.options.show_manual_override_column:
            row_widgets.append(self._create_manual_override_widget(param))
        if change_reason_widget is not None:
            row_widgets.append(change_reason_widget)

        return row_widgets

    def _grid_column_widgets(self, row_widgets: list[tk.Widget], row: int, show_upload_column: bool) -> None:
        """Grid all column widgets for a parameter row."""
        del show_upload_column  # column order is already represented by row_widgets
        for column, widget in enumerate(row_widgets):
            is_parameter_name = column == int(self.options.show_parameter_actions)
            is_change_reason = self.options.show_change_reason_column and column == len(row_widgets) - 1
            sticky = "ew" if is_change_reason else "w" if is_parameter_name or column == 0 else "e"
            widget.grid(row=row, column=column, sticky=sticky, padx=(0, 5) if is_change_reason else 0)

    def _get_change_reason_column_index(self, show_upload_column: bool) -> int:
        """
        Get the column index for the change reason entry.

        Args:
            show_upload_column: Whether the upload column is shown

        Returns:
            Column index for change reason entry

        """
        base_column_count = 5 + int(self.options.show_parameter_actions)
        return base_column_count + int(show_upload_column) + int(self.options.show_manual_override_column)

    def _configure_table_columns(self, show_upload_column: bool) -> None:
        """Configure table column weights and sizes."""
        if (
            self.options.show_parameter_actions
            and self.options.show_manual_override_column
            and self.options.show_change_reason_column
        ):
            self.view_port.columnconfigure(0, weight=0)
            self.view_port.columnconfigure(1, weight=0, minsize=120)
            self.view_port.columnconfigure(2, weight=0)
            self.view_port.columnconfigure(3, weight=0)
            self.view_port.columnconfigure(4, weight=0)
            self.view_port.columnconfigure(5, weight=0)
            if show_upload_column:
                self.view_port.columnconfigure(6, weight=0)
                self.view_port.columnconfigure(7, weight=0)
            else:
                self.view_port.columnconfigure(6, weight=0)
            self.view_port.columnconfigure(self._get_change_reason_column_index(show_upload_column), weight=1)
            return

        column_count = (
            5
            + int(self.options.show_parameter_actions)
            + int(show_upload_column)
            + int(self.options.show_manual_override_column)
            + int(self.options.show_change_reason_column)
        )
        parameter_name_column = int(self.options.show_parameter_actions)
        for column in range(column_count):
            self.view_port.columnconfigure(column, weight=0, minsize=120 if column == parameter_name_column else 0)
        if self.options.show_change_reason_column:
            self.view_port.columnconfigure(self._get_change_reason_column_index(show_upload_column), weight=1)

    def _create_delete_button(self, param_name: str) -> ttk.Button:
        """Create a delete button for a parameter."""
        delete_button = ttk.Button(
            self.view_port, text=_("Del"), style="narrow.TButton", command=lambda: self._on_parameter_delete(param_name)
        )
        tooltip_msg = _("Delete {param_name} from the {self.parameter_editor.current_file} file")
        self._show_tooltip(delete_button, tooltip_msg.format(**locals()))
        return delete_button

    def _create_parameter_name(self, param: ArduPilotParameter) -> ttk.Label:
        """Create a label displaying the parameter name."""
        parameter_label = ttk.Label(
            self.view_port,
            text=param.name + (" " * (16 - len(param.name))),
            background="purple1"
            if param.is_readonly
            else "yellow"
            if param.is_calibration
            else ttk.Style(self.main_frame).lookup("TFrame", "background"),
        )

        tooltip_parameter_name = param.tooltip_new_value
        if tooltip_parameter_name:
            self._show_tooltip(parameter_label, tooltip_parameter_name)
        return parameter_label

    def _create_flightcontroller_value(self, param: ArduPilotParameter) -> ttk.Label:
        """Create a label displaying the flight controller value."""
        if param.has_fc_value:
            if param.fc_value_equals_default_value:
                # If it matches default, set the background color to light blue
                flightcontroller_value = ttk.Label(self.view_port, text=param.fc_value_as_string, background="light blue")
            elif param.fc_value_is_below_limit():
                flightcontroller_value = ttk.Label(self.view_port, text=param.fc_value_as_string, background="orangered")
            elif param.fc_value_is_above_limit() or param.fc_value_has_unknown_bits_set():
                flightcontroller_value = ttk.Label(self.view_port, text=param.fc_value_as_string, background="red3")
            else:
                # Otherwise, set the background color to the default color
                flightcontroller_value = ttk.Label(self.view_port, text=param.fc_value_as_string)
        else:
            flightcontroller_value = ttk.Label(self.view_port, text=_("N/A"), background="orange")

        tooltip_fc_value = param.tooltip_fc_value
        if tooltip_fc_value:
            self._show_tooltip(flightcontroller_value, tooltip_fc_value)
        return flightcontroller_value

    def _create_value_different_label(self, param: ArduPilotParameter) -> ttk.Label:
        """Create a label indicating if the new value is different from current FC value."""
        return ttk.Label(self.view_port, text=NEW_VALUE_DIFFERENT_STR if param.is_different_from_fc else " ")

    def _open_bitmask_selection_if_editable(
        self,
        event: tk.Event,
        param: ArduPilotParameter,
        change_reason_widget: ttk.Entry | None,
        value_is_different_label: ttk.Label,
    ) -> None:
        """Open the bitmask editor only when its value widget is editable."""
        if str(event.widget.cget("state")) != "disabled":
            self._open_bitmask_selection_window(event, param, change_reason_widget, value_is_different_label)

    def _handle_parameter_value_update(
        self, param: ArduPilotParameter, new_value: str, include_range_check: bool = True
    ) -> bool:
        """Delegate parameter updates to the presenter and translate the result for the UI."""
        result = (
            self.parameter_editor.update_parameter_object(param, new_value, include_range_check=include_range_check)
            if self.parameters is not None
            else self.parameter_editor.update_parameter_value(
                param.name,
                new_value,
                include_range_check=include_range_check,
            )
        )
        return self._handle_parameter_value_update_result(result, param, new_value)

    def _handle_parameter_value_update_result(
        self, result: ParameterValueUpdateResult, param: ArduPilotParameter, new_value: str
    ) -> bool:
        """Convert presenter update results into concrete UI actions."""
        if result.status is ParameterValueUpdateStatus.UPDATED:
            return True
        if result.status is ParameterValueUpdateStatus.UNCHANGED:
            return False
        if result.status is ParameterValueUpdateStatus.ERROR:
            self._dialogs.show_error(result.title or _("Error"), result.message or _("Unknown error."))
            return False
        if result.status is ParameterValueUpdateStatus.CONFIRM_OUT_OF_RANGE:
            prompt = (result.message or "") + _(" Use out-of-range value?")
            step = self.parameter_editor.current_file
            if self._dialogs.ask_yes_no(result.title or _("Out-of-range value"), prompt) and (
                self.parameters is not None
                or (
                    self.parameter_editor.current_file == step
                    and self.parameter_editor.current_step_parameters.get(param.name) is param
                )
            ):
                forced_result = (
                    self.parameter_editor.update_parameter_object(param, new_value, include_range_check=False)
                    if self.parameters is not None
                    else self.parameter_editor.update_parameter_value(param.name, new_value, include_range_check=False)
                )
                return self._handle_parameter_value_update_result(forced_result, param, new_value)
            return False
        return False

    def _update_combobox_style_on_selection(
        self,
        combobox_widget: PairTupleCombobox,
        param: ArduPilotParameter,
        event: tk.Event,
        change_reason_widget: ttk.Entry | None,
        value_is_different_label: ttk.Label,
    ) -> None:
        """Update the combobox style based on selection."""
        new_value_str = combobox_widget.get_selected_key() or ""

        # Use centralized error handling for parameter value updates
        if self._handle_parameter_value_update(param, new_value_str, include_range_check=False):
            # Success: mark edited and sync the ArduPilotParameter back to filesystem
            if change_reason_widget is not None:
                show_tooltip(change_reason_widget, param.tooltip_change_reason)
            value_is_different_label.config(text=NEW_VALUE_DIFFERENT_STR if param.is_different_from_fc else " ")

        combobox_widget.configure(
            style="default_v.TCombobox" if param.new_value_equals_default_value else "readonly.TCombobox"
        )
        event.width = NEW_VALUE_WIDGET_WIDTH
        combobox_widget.on_combo_configure(event)

    @staticmethod
    def _update_new_value_entry_text(new_value_entry: ttk.Entry, param: ArduPilotParameter) -> None:
        """Update the new value entry text and style."""
        if isinstance(new_value_entry, PairTupleCombobox):
            # Only ttk.Entry widgets support style configuration
            return
        new_value_entry.delete(0, tk.END)
        new_value_entry.insert(0, param.value_as_string)
        if param.new_value_equals_default_value:
            style = "default_v.TEntry"
        elif param.is_below_limit():
            style = "below_limit.TEntry"
        elif param.is_above_limit() or param.has_unknown_bits_set():
            style = "above_limit.TEntry"
        else:
            style = "TEntry"
        new_value_entry.configure(style=style)

    def _copy_fc_value_to_new_value(
        self,
        param: ArduPilotParameter,
        new_value_entry: PairTupleCombobox | ttk.Entry,
        change_reason_widget: ttk.Entry | None,
        value_is_different_label: ttk.Label,
    ) -> None:
        """Replace the new value with the flight controller value, applying it like a typed Return (Ctrl-R)."""
        if new_value_entry.instate(("disabled",)) or not param.has_fc_value:
            return
        if not isinstance(new_value_entry, PairTupleCombobox):
            # A confirmation dialog can trigger FocusOut while the update is still in progress.
            new_value_entry.delete(0, tk.END)
            new_value_entry.insert(0, param.fc_value_as_string)
            self._last_return_values[new_value_entry] = new_value_entry.get()
        # A controller can report a choice code newer than the local metadata.
        if self._handle_parameter_value_update(
            param, param.fc_value_as_string, include_range_check=not param.is_multiple_choice
        ):
            if change_reason_widget is not None:
                show_tooltip(change_reason_widget, param.tooltip_change_reason)
            value_is_different_label.config(text=NEW_VALUE_DIFFERENT_STR if param.is_different_from_fc else " ")
        if isinstance(new_value_entry, PairTupleCombobox):
            new_value_entry.set(param.get_selected_value_from_dict() or param.value_as_string)
            new_value_entry.configure(
                style="default_v.TCombobox" if param.new_value_equals_default_value else "readonly.TCombobox"
            )
            displayed_value: str | None = new_value_entry.get_selected_key()
        else:
            self._update_new_value_entry_text(new_value_entry, param)
            displayed_value = new_value_entry.get()
        # The FocusOut that follows Ctrl-R must not repeat the update, or an out-of-range value would be confirmed twice
        if displayed_value is not None:
            self._last_return_values[new_value_entry] = displayed_value

    def _set_external_value_widget_editability(self, param: ArduPilotParameter, editable: bool) -> None:
        """Update one external row after its Manual checkbox changes."""
        widget = self._new_value_widgets[param.name]
        if isinstance(widget, PairTupleCombobox):
            if not editable:
                widget.set(param.get_selected_value_from_dict() or param.value_as_string)
            widget.configure(state="readonly" if editable else "disabled")
            return

        background = "white" if editable else "light grey"
        # A disabled ttk.Entry ignores delete()/insert().  Synchronize its
        # displayed value while it is writable, then apply its final state.
        widget.configure(state="normal", background=background)
        self._update_new_value_entry_text(widget, param)
        widget.configure(state="normal" if editable else "disabled")

    def _create_new_value_entry(  # pylint: disable=too-many-statements # noqa: PLR0915
        self,
        param: ArduPilotParameter,
        change_reason_widget: ttk.Entry | None,
        value_is_different_label: ttk.Label,
    ) -> PairTupleCombobox | ttk.Entry:
        """Create an entry widget for editing the parameter value."""
        new_value_entry: PairTupleCombobox | ttk.Entry
        value_is_editable = self.options.values_editable or param.name in self.options.manually_editable_parameters

        # Check if parameter has values dictionary
        if param.is_multiple_choice:
            selected_value = param.get_selected_value_from_dict()
            new_value_entry = PairTupleCombobox(
                self.view_port,
                list(param.choices_dict.items()),
                param.value_as_string,
                param.name,
                style="TCombobox"
                if not param.is_editable or not value_is_editable
                else "default_v.TCombobox"
                if param.new_value_equals_default_value
                else "readonly.TCombobox",
            )
            new_value_entry.set(selected_value)
            font_family, font_size = get_widget_font_family_and_size(new_value_entry)
            font_size -= 2 if platform_system() == "Windows" else -1
            new_value_entry.config(
                state="readonly" if value_is_editable and param.is_editable else "disabled",
                width=NEW_VALUE_WIDGET_WIDTH,
                font=(font_family, font_size),
            )
            new_value_entry.bind(  # type: ignore[call-overload] # workaround a mypy issue
                "<<ComboboxSelected>>",
                lambda event: self._update_combobox_style_on_selection(
                    new_value_entry, param, event, change_reason_widget, value_is_different_label
                ),
                "+",
            )

            # Set up mouse wheel handling to prevent unwanted value changes
            setup_combobox_mousewheel_handling(new_value_entry)
        else:
            new_value_entry = ttk.Entry(self.view_port, width=NEW_VALUE_WIDGET_WIDTH + 1, justify=tk.RIGHT)
            self._update_new_value_entry_text(new_value_entry, param)

        # Store error messages for forced and derived parameters
        forced_error_msg = _(
            "This parameter already has the correct value for this configuration step.\n"
            "You must not change it, as this would defeat the purpose of this configuration step.\n\n"
            "Tick the manual override checkbox to the right if you have a good reason to override it."
        )
        derived_error_msg = _(
            "This parameter value has been derived from information you entered in the component editor window.\n"
            "You need to change the information on that window to update the value here.\n"
        )

        # Function to show the appropriate error message
        def show_parameter_error(event: tk.Event) -> None:  # pylint: disable=unused-argument # noqa: ARG001
            if param.is_forced:
                self._dialogs.show_error(_("Forced Parameter"), forced_error_msg)
            elif param.is_derived:
                self._dialogs.show_error(_("Derived Parameter"), derived_error_msg)

        def _on_parameter_value_change(event: tk.Event) -> None:
            """Handle changes to parameter values."""
            # Get the new value string from the Entry widget (always treat as string)
            new_value = (
                event.widget.get_selected_key()
                if isinstance(event.widget, PairTupleCombobox)
                else event.widget.get()
                if isinstance(event.widget, (ttk.Entry, tk.Entry))
                else None
            )

            # If we couldn't extract a string, abort early
            if new_value is None:
                return

            # Prevent duplicate execution when both Return and FocusOut events are triggered
            # EventType.KeyPress for Return/Enter, EventType.FocusOut for focus loss
            if (
                hasattr(event, "type")
                and event.type == tk.EventType.FocusOut
                and event.widget in self._last_return_values
                # Check if the widget still has the same value as when Return was pressed
                # If Return was just pressed, skip FocusOut to avoid duplicate processing
                and new_value == self._last_return_values[event.widget]
            ):
                # Clear the flag and skip processing
                del self._last_return_values[event.widget]
                return

            # Mark that Return was pressed with this value (for FocusOut deduplication)
            if hasattr(event, "type") and event.type == tk.EventType.KeyPress:  # KeyPress event (Return/Enter)
                self._last_return_values[event.widget] = new_value

            # Use centralized error handling for parameter value updates
            valid = self._handle_parameter_value_update(param, new_value, include_range_check=True)

            if valid:
                logging_debug(_("Parameter %s changed, will later ask if change(s) should be saved to file."), param.name)
                if change_reason_widget is not None:
                    show_tooltip(change_reason_widget, param.tooltip_change_reason)
                value_is_different_label.config(text=NEW_VALUE_DIFFERENT_STR if param.is_different_from_fc else " ")

            # Update the displayed value in the Entry or Combobox
            if isinstance(
                event.widget, (ttk.Entry, tk.Entry)
            ):  # it is a ttk.Entry. The tk.Entry check is just defensive programming
                self._update_new_value_entry_text(event.widget, param)  # type: ignore[arg-type] # workaround a mypy bug
            elif isinstance(event.widget, PairTupleCombobox):
                # For PairTupleCombobox, update the style based on whether it matches default value
                self._update_combobox_style_on_selection(
                    event.widget,
                    param,
                    event,
                    change_reason_widget,
                    value_is_different_label,
                )

        if not param.is_editable:
            new_value_entry.config(state="disabled", background="light grey")
            new_value_entry.bind("<Button-1>", show_parameter_error)
            # Also bind to right-click for completeness
            new_value_entry.bind("<Button-3>", show_parameter_error)
        else:
            if not value_is_editable:
                new_value_entry.config(state="disabled", background="light grey")
            if param.is_bitmask:
                new_value_entry.bind(
                    "<Double-Button-1>",
                    lambda event: self._open_bitmask_selection_if_editable(
                        event,
                        param,
                        change_reason_widget,
                        value_is_different_label,
                    ),
                )
            new_value_entry.bind("<FocusOut>", _on_parameter_value_change)
            new_value_entry.bind("<Return>", _on_parameter_value_change)
            new_value_entry.bind("<KP_Enter>", _on_parameter_value_change)
            # Manual can enable an external row after its widgets are created.
            for sequence in ("<Control-r>", "<Control-R>"):
                new_value_entry.bind(
                    sequence,
                    lambda _event: self._copy_fc_value_to_new_value(
                        param, new_value_entry, change_reason_widget, value_is_different_label
                    ),
                    add="+",
                )

        tooltip_new_value = param.tooltip_new_value
        if tooltip_new_value:
            self._show_tooltip(new_value_entry, tooltip_new_value)

        # Expose handlers for tests so they can be triggered without tkinter events
        new_value_entry.testing_on_parameter_value_change = _on_parameter_value_change  # type: ignore[attr-defined]
        new_value_entry.testing_show_parameter_error = show_parameter_error  # type: ignore[attr-defined]
        return new_value_entry

    def _open_bitmask_selection_window(  # pylint: disable=too-many-locals, too-many-statements # noqa: PLR0915
        self,
        event: tk.Event,
        param: ArduPilotParameter,
        change_reason_widget: ttk.Entry | None,
        value_is_different_label: ttk.Label,
    ) -> None:
        """Open a window to select bitmask options."""

        def on_close() -> None:
            try:
                checked_keys = {int(key) for key, var in checkbox_vars.items() if var.get()}
            except (ValueError, TypeError) as e:
                logging_exception(_("Error getting {param_name} checked keys: %s").format(param_name=param.name), e)
                self._dialogs.show_error(
                    _("Error"), _("Could not get {param_name} checked keys. Please try again.").format(param_name=param.name)
                )
                return

            # Use centralized error handling for parameter value updates
            bitmask_value = BitmaskHelper.get_value_from_keys(checked_keys)
            valid = self._handle_parameter_value_update(param, str(bitmask_value), include_range_check=True)

            # Recovery can repaint rows while this dialog's nested event loop runs.
            value_widget = self._new_value_widgets.get(param.name, event.widget)
            difference_label = self._value_is_different_labels.get(param.name, value_is_different_label)
            if valid and change_reason_widget is not None and change_reason_widget.winfo_exists():
                show_tooltip(change_reason_widget, param.tooltip_change_reason)
            if valid and difference_label.winfo_exists():
                difference_label.config(text=NEW_VALUE_DIFFERENT_STR if param.is_different_from_fc else " ")

            # Update new_value_entry with the new decimal value
            # For bitmask windows, event.widget should always be ttk.Entry (not PairTupleCombobox)
            # since bitmasks are only created for Entry widgets, not Comboboxes
            if isinstance(value_widget, ttk.Entry) and value_widget.winfo_exists():
                self._update_new_value_entry_text(value_widget, param)

            # Release the modal grab and destroy the window
            if sys_platform != "darwin":
                window.grab_release()
            window.destroy()
            if not self.main_frame.winfo_exists():
                return
            # Issue a FocusIn event on something else than new_value_entry to prevent endless looping
            self.main_frame.focus_set()
            # Run the Tk event loop once to process the event
            if not is_macos_sequoia_or_older():
                self.main_frame.update_idletasks()
            # Re-bind the FocusIn event to new_value_entry
            if event.widget.winfo_exists():
                event.widget.bind(
                    "<Double-Button-1>",
                    lambda event: self._open_bitmask_selection_if_editable(
                        event,
                        param,
                        change_reason_widget,
                        value_is_different_label,
                    ),
                )

        def is_widget_visible(widget: tk.Misc | None) -> bool:
            return bool(widget and widget.winfo_ismapped())

        def focus_out_handler(_event: tk.Event) -> None:
            if not is_widget_visible(window.focus_get()):
                on_close()

        def get_param_value_msg(_param_name: str, checked_keys: set[int]) -> str:
            _new_decimal_value = BitmaskHelper.get_value_from_keys(checked_keys)
            text = _("{_param_name} Value: {_new_decimal_value}")
            return text.format(**locals())

        def update_label() -> None:
            checked_keys = {key for key, var in checkbox_vars.items() if var.get()}
            close_label.config(text=get_param_value_msg(param.name, checked_keys))

        # Temporarily unbind the FocusIn event to prevent triggering the window again
        event.widget.unbind("<Double-Button-1>")
        window = tk.Toplevel(self.main_frame.master)
        window.withdraw()  # Hide the window until it's fully set up
        title = _("Select {param.name} Bitmask Options")
        window.title(title.format(**locals()))
        checkbox_vars = {}

        main_frame = ttk.Frame(window)
        main_frame.pack(expand=True, fill=tk.BOTH)

        # Bitmask windows are only opened for ttk.Entry widgets, not PairTupleCombobox
        # since comboboxes have predefined values and don't use bitmasks
        if not isinstance(event.widget, ttk.Entry):
            return

        # Convert new_value to a set of checked keys
        new_value_str = event.widget.get() or "0"
        try:
            new_value = int(new_value_str)
        except (ValueError, TypeError):
            self._dialogs.show_error(
                _("Invalid Bitmask Value"),
                _("The new value '{new_value_str}' is not a valid integer for the {param.name} bitmask.").format(**locals()),
            )
            new_value = 0
        checked_keys = BitmaskHelper.get_checked_keys(new_value, param.bitmask_dict)

        for i, (key, value) in enumerate(param.bitmask_dict.items()):
            var = tk.BooleanVar(value=key in checked_keys)
            checkbox_vars[key] = var
            checkbox = ttk.Checkbutton(main_frame, text=value, variable=var, command=update_label)
            checkbox.grid(row=i, column=0, sticky="w")

        # Add a read-only label displaying the current new_decimal_value
        close_label = ttk.Label(main_frame, text=get_param_value_msg(param.name, checked_keys))
        close_label.grid(row=len(param.bitmask_dict), column=0, pady=10)

        # Bind the on_close function to the window's WM_DELETE_WINDOW protocol
        window.protocol("WM_DELETE_WINDOW", on_close)
        window.bind("<FocusOut>", focus_out_handler)
        for child in window.winfo_children():
            child.bind("<FocusOut>", focus_out_handler)

        # Make sure the window is visible and properly positioned
        window.transient(self._get_parent_toplevel())
        window.deiconify()

        self._open_bitmask_editors += 1
        try:
            self._center_and_focus_window(window)
            window.wait_window()
        finally:
            self._open_bitmask_editors -= 1

    def _create_unit_label(self, param: ArduPilotParameter) -> ttk.Label:
        """Create a label displaying the parameter unit."""
        unit_label = ttk.Label(self.view_port, text=param.unit)
        unit_tooltip = param.tooltip_unit
        if unit_tooltip:
            self._show_tooltip(unit_label, unit_tooltip)
        return unit_label

    def _toggle_all_upload_checkbuttons(self, _event: tk.Event | None = None) -> None:
        """Alternate between clearing and selecting every uploadable row in the table."""
        if not self.parameter_editor.is_fc_connected:
            return
        parameters = self.parameters if self.parameters is not None else self.parameter_editor.current_step_parameters
        self.upload_selection.toggle_all(parameters)
        for name, variable in self.upload_checkbutton_var.items():
            variable.set(self.upload_selection.get(name, parameters.get(name), True, external=self.parameters is not None))

    def _create_upload_checkbutton(self, param_name: str) -> ttk.Checkbutton:
        """Bind a checkbox to the shared selection for this parameter."""
        parameters = self.parameters if self.parameters is not None else self.parameter_editor.current_step_parameters
        param = parameters.get(param_name)
        connected = self.parameter_editor.is_fc_connected
        selected = self.upload_selection.get(param_name, param, connected, external=self.parameters is not None)
        variable = tk.BooleanVar(master=self.view_port, value=selected)
        self.upload_checkbutton_var[param_name] = variable
        selection = self.upload_selection
        interpreter = self.view_port.tk

        # Tcl retains the callback until the variable is destroyed. Keep the variable and table out of its closure.
        def update_selection(variable_name: str, _index: str, _operation: str) -> None:
            selection.set(param_name, selected=interpreter.getboolean(interpreter.call("set", f"::{variable_name}")))

        variable.trace_add("write", update_selection)
        upload_checkbutton = ttk.Checkbutton(self.view_port, variable=variable)
        selectable = self.upload_selection.is_selectable(param, connected, external=self.parameters is not None)
        upload_checkbutton.configure(state="normal" if selectable else "disabled")
        msg = _("When selected upload {param_name} new value to the flight controller")
        self._show_tooltip(upload_checkbutton, msg.format(**locals()))
        return upload_checkbutton

    def _create_manual_override_widget(self, param: ArduPilotParameter) -> ttk.Checkbutton | ttk.Label:
        """
        Create a manual override checkbox for forced/derived params, or an empty label for others.

        External rows use temporary per-row editing. Normal forced or derived rows retain
        their persisted manual-override behavior.
        """
        if self.options.manual_override_for_all_parameters:
            if param.is_readonly:
                return ttk.Label(self.view_port, text="")

            var = tk.BooleanVar(value=param.name in self.options.manually_editable_parameters)

            def on_external_toggle() -> None:
                if var.get():
                    self.options.manually_editable_parameters.add(param.name)
                    upload_selection = self.upload_checkbutton_var.get(param.name)
                    if upload_selection is not None:
                        upload_selection.set(True)
                else:
                    self.options.manually_editable_parameters.discard(param.name)
                    param.reset_new_value_to_file_value()
                    difference_label = getattr(self, "_value_is_different_labels", {}).get(param.name)
                    if difference_label is not None:
                        difference_label.config(text=NEW_VALUE_DIFFERENT_STR if param.is_different_from_fc else " ")
                self._set_external_value_widget_editability(param, var.get())

            checkbox = ttk.Checkbutton(self.view_port, variable=var, command=on_external_toggle)
            checkbox._manual_override_var = var  # type: ignore[attr-defined]  # noqa: SLF001 # pylint: disable=protected-access
            self._show_tooltip(
                checkbox,
                _("Allow this parameter value to be edited before upload. The file will not be changed."),
            )
            return checkbox

        if not (param.is_forced or param.is_derived) or param.is_readonly:
            return ttk.Label(self.view_port, text="")

        var = tk.BooleanVar(value=param.is_manual_override)

        def on_toggle() -> None:
            editor = self.parameter_editor
            if self.parameters is None and editor.current_step_parameters.get(param.name) is not param:
                return
            current_scroll = self.canvas.yview()[0]
            if self.parameters is None:
                editor.set_manual_override(param.name, enabled=var.get())
            else:
                param.set_manual_override(var.get())
            self.parameter_editor_window.repopulate_parameter_table()
            self.canvas.yview_moveto(current_scroll)

        checkbox = ttk.Checkbutton(self.view_port, variable=var, command=on_toggle)
        checkbox._manual_override_var = var  # type: ignore[attr-defined]  # noqa: SLF001 # pylint: disable=protected-access # keep var alive
        tooltip_msg = _(
            "When checked, allows manual editing of this forced or derived parameter value and change reason.\n"
        ) + _("When unchecked, reverts to the forced or derived value.")
        self._show_tooltip(checkbox, tooltip_msg)
        return checkbox

    def _create_change_reason_entry(self, param: ArduPilotParameter) -> ttk.Entry:
        """Create an entry for the parameter change reason."""
        change_reason_entry = ttk.Entry(self.view_port, background="white")
        change_reason_entry.insert(0, param.change_reason)

        if not param.is_editable:
            change_reason_entry.config(state="disabled", background="light grey")
        else:
            # Run in the same event, after TEntry handles clipboard or primary selection paste.
            tags = change_reason_entry.bindtags()
            change_reason_entry.bindtags((*tags[:2], _CHANGE_REASON_PASTE_TAG, *tags[2:]))
            if not change_reason_entry.bind_class(_CHANGE_REASON_PASTE_TAG, "<<Paste>>"):
                change_reason_entry.bind_class(_CHANGE_REASON_PASTE_TAG, "<<Paste>>", _on_change_reason_paste)
                change_reason_entry.bind_class(_CHANGE_REASON_PASTE_TAG, "<<PasteSelection>>", _on_change_reason_paste)

            def _on_change_reason_change(event: tk.Event) -> None:
                new_comment = _normalize_change_reason(change_reason_entry)

                # Prevent duplicate execution when both Return and FocusOut events are triggered
                if (
                    hasattr(event, "type")
                    and event.type == tk.EventType.FocusOut
                    and change_reason_entry in self._last_return_values
                    and new_comment == self._last_return_values[change_reason_entry]
                ):
                    # Clear the flag and skip processing
                    del self._last_return_values[change_reason_entry]
                    return

                # Mark that Return was pressed with this value (for FocusOut deduplication)
                if hasattr(event, "type") and event.type == tk.EventType.KeyPress:  # KeyPress event (Return/Enter)
                    self._last_return_values[change_reason_entry] = new_comment

                old_comment = param.change_reason
                editor = self.parameter_editor
                if self.parameters is not None:
                    changed = param.set_change_reason(new_comment)
                elif editor.current_step_parameters.get(param.name) is param:
                    changed = editor.set_change_reason(param.name, new_comment)
                else:
                    return
                if changed:
                    logging_debug(
                        _("Parameter %s change reason changed from %s to %s, will later ask if should be saved to file."),
                        param.name,
                        old_comment,
                        new_comment,
                    )

            change_reason_entry.bind("<FocusOut>", _on_change_reason_change)
            change_reason_entry.bind("<Return>", _on_change_reason_change)
            change_reason_entry.bind("<KP_Enter>", _on_change_reason_change)

        self._show_tooltip(change_reason_entry, param.tooltip_change_reason)

        # Expose handler for tests to call without user events
        if param.is_editable:
            change_reason_entry.testing_on_change_reason_change = _on_change_reason_change  # type: ignore[attr-defined]
        return change_reason_entry

    def _on_parameter_delete(self, param_name: str) -> None:
        """Handle parameter deletion."""
        editor = self.parameter_editor
        step = editor.current_file
        parameter = editor.current_step_parameters.get(param_name)
        msg = _("Are you sure you want to delete the {param_name} parameter?").format(param_name=param_name)
        if self._dialogs.ask_yes_no(step, msg):
            if editor.current_file != step or editor.current_step_parameters.get(param_name) is not parameter:
                return
            # Capture current vertical scroll position
            current_scroll_position = self.canvas.yview()[0]

            # Delete the parameter
            editor.delete_parameter_from_current_file(param_name)
            self.parameter_editor_window.repopulate_parameter_table()

            # Restore the scroll position
            self.canvas.yview_moveto(current_scroll_position)

    def _create_parameter_add_dialog_widgets(
        self,
        window: BaseWindow,
    ) -> tuple[tk.StringVar, ttk.Entry, tk.Listbox, ttk.Button]:
        """Create and configure all widgets for the parameter add dialog."""
        ttk.Label(window.main_frame, text=_("Name filter:")).pack(pady=(5, 0))

        search_var: tk.StringVar = tk.StringVar()
        search_entry: ttk.Entry = ttk.Entry(window.main_frame, textvariable=search_var)
        search_entry.pack(fill="x", padx=10)
        show_tooltip(
            search_entry,
            _(
                "Type part of a parameter name to filter the list.\n"
                "Press Enter to add all filtered parameters,\n"
                "or only the selected ones if any are selected."
            ),
        )

        ttk.Label(window.main_frame, text=_("(Use Ctrl/Shift for multiple selection)"), font=("TkDefaultFont", 8)).pack(
            pady=(5, 0)
        )
        frame = ttk.Frame(window.main_frame)
        frame.pack(fill="both", expand=True, padx=10, pady=5)

        listbox: tk.Listbox = tk.Listbox(frame, selectmode=tk.EXTENDED)
        listbox.pack(side="left", fill="both", expand=True)

        scrollbar = ttk.Scrollbar(frame, orient="vertical", command=listbox.yview)
        scrollbar.pack(side="right", fill="y")
        listbox.configure(yscrollcommand=scrollbar.set)
        show_tooltip(
            listbox,
            _(
                "Double-click to add single parameter\n"
                "Ctrl+click to select multiple one-by-one\n"
                "Shift+click to select multiple by range\n"
                "Ctrl+A: Select all\n"
                "Ctrl+D: Deselect all\n"
                "Return: Add selected"
            ),
        )

        add_button: ttk.Button = ttk.Button(window.main_frame, text=_("No parameter selected"), state="disabled")
        add_button.pack(pady=10)

        return search_var, search_entry, listbox, add_button

    def _bulk_add_parameters_and_show_feedback(
        self, param_names: list[str], dialog_window: BaseWindow, original_step: str
    ) -> None:
        """
        Execute bulk parameter addition and display feedback to user.

        Args:
            param_names: List of parameter names to add (should be uppercase)
            dialog_window: The add parameter dialog window to close after operation
            original_step: Step that supplied the parameter choices

        Side Effects:
            - Adds parameters to the current configuration file
            - Updates the parameter editor table display
            - Scrolls to bottom if parameters were added
            - Displays feedback popup based on operation results
            - Closes the dialog window

        Note:
            This method orchestrates the UI workflow. The business logic is in
            ParameterEditor.bulk_add_parameters() and message generation is in
            ParameterEditor.generate_bulk_add_feedback_message() for better testability.

        """
        # On macOS the dialog has no grab, so navigation can occur even during confirmation.
        if self.parameter_editor.current_file != original_step:
            dialog_window.root.destroy()
            show_warning_popup(_("Step changed"), _("Open the Add parameter(s) dialog again for the current step."))
            return
        added, skipped, failed = self.parameter_editor.add_parameters_to_current_file(param_names)
        self._show_bulk_add_parameters_feedback(added, skipped, failed)

        # Release the modal grab before destroying the window
        if sys_platform != "darwin":
            dialog_window.root.grab_release()
        dialog_window.root.destroy()

    def _show_bulk_add_parameters_feedback(self, added: list[str], skipped: list[str], failed: list[str]) -> None:
        """
        Show bulk add parameter(s) results/feedback.

        Args:
            added: List of successfully added parameter names
            skipped: List of skipped parameter names (already exist)
            failed: List of failed parameter names (invalid or errors)

        """
        # Update UI if parameters were added
        if added:
            self._pending_scroll_to_bottom = True
            self.parameter_editor_window.repopulate_parameter_table()

        # Generate and show feedback message
        message_type, title, message = self.parameter_editor.generate_bulk_add_feedback_message(added, skipped, failed)

        if message_type == "success":
            pass  # Silent success - no popup needed for clean operation
        elif message_type == "warning":
            show_warning_popup(title, message)
        elif message_type == "info":
            show_info_popup(title, message)
        elif message_type == "error":
            show_error_popup(title, message)

    def _on_parameter_add(self) -> None:
        """Handle parameter addition."""
        add_parameter_window = BaseWindow(self._get_parent_root())
        add_parameter_window.root.title(_("Add parameter(s)"))
        add_parameter_window.root.geometry(add_parameter_window.calculate_scaled_geometry(250, 400))
        add_parameter_window.root.transient(self._get_parent_toplevel())

        original_step = self.parameter_editor.current_file
        all_params = self.parameter_editor.get_possible_add_param_names()
        search_var, search_entry, listbox, add_button = self._create_parameter_add_dialog_widgets(add_parameter_window)

        # Define event handlers as closures with access to widgets
        def update_selection_info() -> None:
            count = len(listbox.curselection())  # type: ignore[no-untyped-call]
            if count == 0:
                add_button.config(text=_("No parameter selected"), state="disabled")
            elif count == 1:
                add_button.config(text=_("Add selected parameter"), state="normal")
            else:
                add_button.config(text=_("Add %d selected parameters") % count, state="normal")

        def refresh_list(*_: object) -> None:
            listbox.delete(0, tk.END)
            query = search_var.get().lower()
            for p in [p for p in all_params if query in p.lower()]:
                listbox.insert(tk.END, p)
            update_selection_info()

        def add_selected(*, first_only: bool = False) -> None:
            indices = listbox.curselection()  # type: ignore[no-untyped-call]
            selected = [listbox.get(i).upper() for i in (indices[:1] if first_only else indices)]
            if not selected:
                return
            if len(selected) > ParameterEditor.MAX_BULK_ADD_SUGGESTIONS:
                message = _(
                    "Adding many parameters at once can make it difficult to track changes and may impact GUI performance.\n"
                    "Are you sure you want to add all %d parameters?"
                ) % len(selected)
                if not self._dialogs.ask_yes_no(_("Confirm bulk addition"), message):
                    return
            self._bulk_add_parameters_and_show_feedback(selected, add_parameter_window, original_step)

        # Bind events
        search_var.trace_add("write", refresh_list)
        search_entry.bind(
            "<Return>",
            lambda _: (
                listbox.selection_set(0, tk.END) if not listbox.curselection() and listbox.size() > 0 else None,  # type: ignore[func-returns-value, no-untyped-call]
                add_selected(),  # type: ignore[func-returns-value]
            )[1],
        )
        listbox.bind("<<ListboxSelect>>", lambda _: update_selection_info())
        listbox.bind("<Double-Button-1>", lambda _: add_selected(first_only=True))
        listbox.bind("<Return>", lambda _: add_selected())
        listbox.bind("<Control-a>", lambda _: (listbox.selection_set(0, tk.END), update_selection_info(), "break")[2])  # type: ignore[func-returns-value]
        listbox.bind("<Control-A>", lambda _: (listbox.selection_set(0, tk.END), update_selection_info(), "break")[2])  # type: ignore[func-returns-value]
        listbox.bind("<Control-d>", lambda _: (listbox.selection_clear(0, tk.END), update_selection_info(), "break")[2])  # type: ignore[func-returns-value]
        listbox.bind("<Control-D>", lambda _: (listbox.selection_clear(0, tk.END), update_selection_info(), "break")[2])  # type: ignore[func-returns-value]
        add_parameter_window.root.bind("<Return>", lambda _: add_selected())

        def on_escape(_event: tk.Event) -> None:
            """Handle Escape key to close the window."""
            if sys_platform != "darwin":
                add_parameter_window.root.grab_release()
            add_parameter_window.root.destroy()

        add_parameter_window.root.bind("<Escape>", on_escape)
        add_button.config(command=add_selected)

        refresh_list()
        self._center_and_focus_window(add_parameter_window.root)

        # Ensure focus ends up on the search_entry, not just the window
        add_parameter_window.root.after(0, search_entry.focus_set)

    def _center_and_focus_window(self, window: tk.Toplevel | tk.Tk) -> None:
        BaseWindow.center_window(window, self._get_parent_toplevel())
        window.lift()
        if not is_macos_sequoia_or_older():
            window.update_idletasks()

        # On macOS, grab_set() causes UI freeze (issue #1264), so skip it
        if sys_platform != "darwin":
            window.focus_set()  # focus_force() crashes on Linux/X11 in python3.9 headless environments
            window.grab_set()

    def _confirm_parameter_addition(self, param_name: str) -> bool:
        """Confirm and process parameter addition using ParameterEditor."""
        try:
            if self.parameter_editor.add_parameter_to_current_file(param_name):
                self._pending_scroll_to_bottom = True
                self.parameter_editor_window.repopulate_parameter_table()

                return True
        except InvalidParameterNameError as exc:
            self._dialogs.show_error(_("Invalid parameter name."), str(exc))
            return False
        except OperationNotPossibleError as exc:
            self._dialogs.show_error(_("Operation not possible"), str(exc))
            return False
        return False

    def visible_upload_names(self, *, after_refresh: bool = False) -> Collection[str] | None:
        """Return rendered names, or the filter result for an edit that will repaint the step."""
        if after_refresh:
            return self.parameter_editor.get_different_parameters().keys() if self._show_only_differences else None
        return self.upload_checkbutton_var.keys()

    def _selected_upload_names(self, *, simple: bool = False) -> list[str]:
        parameters = self.parameters if self.parameters is not None else self.parameter_editor.current_step_parameters
        return self.upload_selection.selected_names(
            parameters,
            self.parameter_editor.is_fc_connected,
            visible_names=self.visible_upload_names(),
            simple=simple,
            external=self.parameters is not None,
        )

    def get_upload_selected_params(self, gui_complexity: str) -> ParDict:
        """Get the parameters selected for upload."""
        selected_names = self._selected_upload_names(simple=not self._should_show_upload_column(gui_complexity))
        if self.parameters is not None:
            return self.parameter_editor.parameters_as_par_dict(selected_external_parameters(self.parameters, selected_names))
        return self.parameter_editor.get_parameters_as_par_dict(selected_names)

    def get_unselected_manually_edited_different_parameter_names(self) -> list[str]:
        """Return temporary manual edits that differ from the FC but are not selected for upload."""
        if self.parameters is None:
            return []
        return unselected_manual_edits(
            self.parameters,
            self.options.manually_editable_parameters,
            self._selected_upload_names(),
        )
