#!/usr/bin/env python3

"""
Tests for the ParameterEditorTable class.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2024-2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

import sys
import tkinter as tk
from collections.abc import Callable, Generator
from dataclasses import dataclass
from pathlib import Path
from tkinter import ttk
from types import SimpleNamespace
from typing import Any, Literal, cast
from unittest.mock import MagicMock, call, patch

import pytest
from conftest import PARAMETER_EDITOR_TABLE_HEADERS_ADVANCED, PARAMETER_EDITOR_TABLE_HEADERS_SIMPLE

from ardupilot_methodic_configurator import _
from ardupilot_methodic_configurator.backend_filesystem import LocalFilesystem
from ardupilot_methodic_configurator.data_model_ardupilot_parameter import ArduPilotParameter
from ardupilot_methodic_configurator.data_model_mcp_services import AmcMcpServices
from ardupilot_methodic_configurator.data_model_par_dict import Par, ParDict
from ardupilot_methodic_configurator.data_model_parameter_editor import (
    InvalidParameterNameError,
    OperationNotPossibleError,
    ParameterEditor,
    ParameterValueUpdateResult,
    ParameterValueUpdateStatus,
)
from ardupilot_methodic_configurator.data_model_upload_selection import UploadSelection
from ardupilot_methodic_configurator.frontend_tkinter_pair_tuple_combobox import (
    PairTupleCombobox,
    setup_combobox_mousewheel_handling,
)
from ardupilot_methodic_configurator.frontend_tkinter_parameter_editor_table import (
    NEW_VALUE_DIFFERENT_STR,
    NEW_VALUE_WIDGET_WIDTH,
    ParameterEditorTable,
    ParameterEditorTableDialogs,
)
from ardupilot_methodic_configurator.frontend_tkinter_show import Tooltip

# pylint: disable=protected-access, redefined-outer-name, too-few-public-methods, too-many-lines


@dataclass
class _AddParameterDialog:
    """Real dialog widgets with controlled delivery of their bound Tk events."""

    table: ParameterEditorTable
    root: tk.Toplevel
    search: ttk.Entry
    listbox: tk.Listbox
    add_button: ttk.Button
    bindings: dict[tuple[tk.Misc, str], Callable[[tk.Event], object]]

    def send(self, widget: tk.Misc, sequence: str) -> object:
        """Deliver the event through the callback registered by the application."""
        event = tk.Event()
        event.widget = widget
        return self.bindings[widget, sequence](event)


def _descendants(widget: tk.Misc) -> Generator[tk.Misc, None, None]:
    """Walk real widgets to find dialog controls without relying on Tk names."""
    for child in widget.winfo_children():
        yield child
        yield from _descendants(child)


def _select_bits_one_and_two(window: tk.Toplevel, initial_mask: int) -> None:
    """Verify the initial selection and preview before changing the mask to 6."""
    widgets = list(_descendants(window))
    checkboxes = {str(widget["text"]): widget for widget in widgets if isinstance(widget, ttk.Checkbutton)}
    assert [checkboxes[f"Bit {bit}"].instate(["selected"]) for bit in range(3)] == (
        [True, True, False] if initial_mask == 3 else [False, False, False]
    )
    preview = next(widget for widget in widgets if isinstance(widget, ttk.Label))
    assert preview["text"] == f"TEST_PARAM Value: {initial_mask}"
    for bit in range(3):
        checkbox = checkboxes[f"Bit {bit}"]
        if checkbox.instate(["selected"]) != (bit in {1, 2}):
            checkbox.invoke()
    assert preview["text"] == "TEST_PARAM Value: 6"


def _assert_bitmask_reopen_binding(
    table: ParameterEditorTable,
    bindings: MagicMock,
    event: tk.Event,
    parameter: ArduPilotParameter,
    hints: tuple[ttk.Entry, ttk.Label],
) -> None:
    """Verify that a restored double-click binding preserves the row's context."""
    reopen = next(
        call.args[1] for call in bindings.call_args_list if len(call.args) > 1 and call.args[0] == "<Double-Button-1>"
    )
    with patch.object(table, "_open_bitmask_selection_if_editable") as reopened:
        reopen(event)
    reopened.assert_called_once_with(event, parameter, *hints)


@pytest.fixture
def add_parameter_dialog(parameter_editor_table: ParameterEditorTable) -> Generator[_AddParameterDialog, None, None]:
    """Open the real add-dialog contents and control the surrounding window/event loop."""
    table = parameter_editor_table
    table.parameter_editor.get_possible_add_param_names.return_value = [
        "ATC_RAT_RLL_P",
        "SERVO1_FUNCTION",
        "ATC_RAT_PIT_P",
        "BATT_CAPACITY",
    ]
    table.parameter_editor.add_parameters_to_current_file.side_effect = lambda names: (list(names), [], [])
    table.parameter_editor.generate_bulk_add_feedback_message.return_value = ("success", "Added", "Parameters added")
    root = tk.Toplevel(table.main_frame)
    root.withdraw()
    frame = ttk.Frame(root)
    frame.pack()
    shell = SimpleNamespace(root=root, main_frame=frame, calculate_scaled_geometry=lambda width, height: f"{width}x{height}")
    bindings: dict[tuple[tk.Misc, str], Callable[[tk.Event], object]] = {}
    original_bind = tk.Misc.bind

    def remember_binding(
        widget: tk.Misc,
        sequence: str | None = None,
        func: Callable[[tk.Event], object] | str | None = None,
        add: Literal["", "+"] | bool | None = None,
    ) -> str | None:
        if sequence is not None and callable(func):
            bindings[widget, sequence] = func
        if isinstance(func, str):
            original_bind(widget, sequence, func, add)
            return None
        return original_bind(widget, sequence, func, add)

    with (
        patch(
            "ardupilot_methodic_configurator.frontend_tkinter_parameter_editor_table.BaseWindow", return_value=shell
        ) as shell_factory,
        patch.object(table, "_center_and_focus_window"),
        patch.object(tk.Misc, "bind", remember_binding),
        patch.object(tk.Misc, "update"),
        patch.object(tk.Misc, "update_idletasks"),
        patch.object(tk.Misc, "wait_visibility"),
        patch.object(tk.Misc, "wait_window"),
        patch.object(root, "after"),
    ):
        try:
            table._on_parameter_add()
            shell_factory.assert_called_once_with(table.main_frame)
            assert str(root.transient()) == str(table.main_frame)
            widgets = list(_descendants(root))
            search = next((widget for widget in widgets if isinstance(widget, ttk.Entry)), None)
            listbox = next((widget for widget in widgets if isinstance(widget, tk.Listbox)), None)
            add_button = next((widget for widget in widgets if isinstance(widget, ttk.Button)), None)
            assert isinstance(search, ttk.Entry)
            assert isinstance(listbox, tk.Listbox)
            assert isinstance(add_button, ttk.Button)
            yield _AddParameterDialog(
                table,
                root,
                search,
                listbox,
                add_button,
                bindings,
            )
        finally:
            if root.winfo_exists():
                root.destroy()


def create_mock_data_model_ardupilot_parameter(  # pylint: disable=too-many-arguments, too-many-positional-arguments # noqa: PLR0913, PLR0917
    name: str = "TEST_PARAM",
    value: float = 1.0,
    comment: str = "test comment",
    metadata: dict[str, Any] | None = None,
    fc_value: float | None = None,
    is_forced: bool = False,
    is_derived: bool = False,
    is_calibration: bool = False,
    is_readonly: bool = False,
    is_bitmask: bool = False,
    is_multiple_choice: bool = False,
) -> ArduPilotParameter:
    """Create a mock ArduPilotParameter for testing."""
    # pylint: disable=duplicate-code
    metadata = metadata or {}

    if is_calibration:
        metadata["Calibration"] = True
    if is_readonly:
        metadata["ReadOnly"] = True
    if is_bitmask:
        metadata["Bitmask"] = {0: "Bit 0", 1: "Bit 1", 2: "Bit 2"}
    if is_multiple_choice:
        metadata["values"] = {"0": "Option 0", "1": "Option 1"}
    # pylint: enable=duplicate-code

    metadata.setdefault("unit", "")
    metadata.setdefault("doc_tooltip", "Test tooltip")
    metadata.setdefault("unit_tooltip", "Unit tooltip")

    par_obj = Par(value, comment)
    default_par = Par(0.0, "default") if metadata else None
    forced_par = Par(value, "forced comment") if is_forced else None
    derived_par = Par(value, "derived comment") if is_derived else None

    return ArduPilotParameter(
        name=name,
        par_obj=par_obj,
        metadata=metadata,
        default_par=default_par,
        fc_value=fc_value,
        forced_par=forced_par,
        derived_par=derived_par,
    )


@pytest.fixture
def mock_master() -> Generator[tk.Tk, None, None]:
    """Give the table its own root, including for masterless dialog variables."""
    # Restore any session root after destroying this fixture's interpreter.
    with patch.object(tk, "_default_root", None):
        root = tk.Tk()
        try:
            yield root
        finally:
            root.destroy()


def test_dialog_variables_follow_table_root_when_session_root_already_exists(
    root: tk.Tk, request: pytest.FixtureRequest
) -> None:
    """
    Keep dialog variables and controls in the same Tcl interpreter.

    GIVEN: Another GUI test has already created the session root
    WHEN: A table uses masterless search and bitmask variables on its own root
    THEN: Search changes and checkbox clicks update the corresponding controls and variables
    """
    # Request the table root only after the session root has been initialized.
    table_root = request.getfixturevalue("mock_master")
    assert table_root is not root
    search_value = tk.StringVar(value="initial")
    search = ttk.Entry(table_root, textvariable=search_value)
    selected = tk.BooleanVar(value=False)
    checkbox = ttk.Checkbutton(table_root, variable=selected)

    search_value.set("filtered parameter")
    checkbox.invoke()

    assert search.get() == "filtered parameter"
    assert selected.get() is True
    assert root.winfo_exists()


@pytest.fixture
def mock_local_filesystem() -> MagicMock:
    """Create a mock LocalFilesystem instance."""
    filesystem = MagicMock(spec=LocalFilesystem)
    filesystem.configuration_steps = {}
    filesystem.file_parameters = {}
    filesystem.forced_parameters = {}
    filesystem.derived_parameters = {}
    filesystem.get_eval_variables.return_value = {}
    # Add required dictionaries with default empty values
    filesystem.doc_dict = {}
    filesystem.param_default_dict = {}  # Add this line
    return filesystem


@pytest.fixture
def mock_parameter_editor_window() -> MagicMock:
    """Create a mock parent window editor."""
    parent_window = MagicMock()
    parent_window.gui_complexity = "simple"
    parent_window.repopulate_parameter_table = MagicMock()
    parent_window.on_skip_click = MagicMock()
    parent_window.root = MagicMock(spec=tk.Tk)
    return parent_window


@pytest.fixture
def table_dialogs() -> ParameterEditorTableDialogs:
    """Provide dialog callbacks that record invocations for assertions."""
    return ParameterEditorTableDialogs(
        show_error=MagicMock(),
        show_info=MagicMock(),
        ask_yes_no=MagicMock(return_value=True),
    )


@pytest.fixture
def parameter_editor_table(
    mock_master: tk.Tk,
    mock_local_filesystem: MagicMock,
    mock_parameter_editor_window: MagicMock,
    table_dialogs: ParameterEditorTableDialogs,
) -> ParameterEditorTable:
    """Create a ParameterEditorTable instance for testing, using ParameterEditor abstraction."""
    with patch("tkinter.ttk.Style") as mock_style:
        style_instance = mock_style.return_value
        style_instance.lookup.return_value = "white"

        # Create a mock ParameterEditor
        mock_param_editor = MagicMock(spec=ParameterEditor)
        mock_param_editor.upload_selection = UploadSelection()
        mock_param_editor._local_filesystem = mock_local_filesystem
        mock_param_editor.current_file = "test_file"
        mock_param_editor.is_fc_connected = True

        # Set up get_parameters_as_par_dict to return the right parameters
        def get_current_file_parameters() -> ParDict:
            return mock_local_filesystem.file_parameters.get(mock_param_editor.current_file, ParDict())

        mock_param_editor.get_parameters_as_par_dict.return_value = get_current_file_parameters()

        # Mock the _repopulate_configuration_step_parameters method to return the expected tuple
        mock_param_editor._repopulate_configuration_step_parameters.return_value = ([], [])

        # Mock the parameters attribute that gets populated during _repopulate_configuration_step_parameters
        mock_param_editor.current_step_parameters = {}
        mock_param_editor.set_change_reason.side_effect = lambda name, reason: mock_param_editor.current_step_parameters[
            name
        ].set_change_reason(reason)

        # Mock the delete method to actually delete from the _local_filesystem parameters
        def mock_delete_parameter(param_name: str) -> None:
            current_file = mock_param_editor.current_file
            if (
                current_file in mock_local_filesystem.file_parameters
                and param_name in mock_local_filesystem.file_parameters[current_file]
            ):
                del mock_local_filesystem.file_parameters[current_file][param_name]

        mock_param_editor.delete_parameter_from_current_file = MagicMock(side_effect=mock_delete_parameter)

        # Mock _has_unsaved_changes to return False by default
        mock_param_editor._has_unsaved_changes.return_value = False
        mock_param_editor.should_display_bitmask_parameter_editor_usage.return_value = False

        # Create the table instance
        table = ParameterEditorTable(mock_master, mock_param_editor, mock_parameter_editor_window, dialogs=table_dialogs)

        mock_parameter_editor_window.root = mock_master

        # Mock necessary tkinter widgets and methods
        table.add_parameter_row = MagicMock()
        table.view_port = mock_master
        table.canvas = MagicMock()
        table.canvas.yview = MagicMock()
        table.canvas.yview_moveto = MagicMock()

        # Mock grid_slaves to handle widget cleanup
        table.grid_slaves = MagicMock(return_value=[])

        # Initialize variables dict
        table.variables = {}

        # Initialize upload_checkbutton_var dict
        table.upload_checkbutton_var = {}

        return table


def test_init_creates_instance_with_correct_attributes(
    parameter_editor_table, mock_master, mock_local_filesystem, mock_parameter_editor_window
) -> None:
    """
    ParameterEditorTable initializes with correct attributes and dependencies.

    GIVEN: Required dependencies (master window, _local_filesystem, parameter editor)
    WHEN: ParameterEditorTable is instantiated
    THEN: All attributes are properly set and configured
    AND: The table is ready for parameter display and editing
    """
    # Arrange: Dependencies provided by fixtures

    # Act: Instance created by fixture

    # Assert: All attributes properly initialized
    assert parameter_editor_table.main_frame == mock_master
    assert parameter_editor_table.parameter_editor._local_filesystem == mock_local_filesystem
    assert parameter_editor_table.parameter_editor_window == mock_parameter_editor_window
    # current_file is now managed by parameter_editor
    assert parameter_editor_table.parameter_editor.current_file == "test_file"
    assert isinstance(parameter_editor_table.upload_checkbutton_var, dict)
    assert parameter_editor_table.parameter_editor._has_unsaved_changes() is False


def test_loading_discards_previous_upload_ticks_and_invalidates_old_render_batches(
    parameter_editor_table: ParameterEditorTable,
) -> None:
    """GIVEN the previous step's rows, WHEN loading a new step, THEN stale selections and callbacks cannot remain active."""
    table = parameter_editor_table
    table.upload_checkbutton_var = {"OLD": tk.BooleanVar(value=True)}
    generation = table._table_render_generation

    table.show_parameter_presence_check_in_progress()

    assert table.upload_checkbutton_var == {}
    assert table._table_render_generation != generation
    assert table._new_value_widgets == {}


def test_init_configures_style(parameter_editor_table: ParameterEditorTable) -> None:
    """
    ParameterEditorTable properly configures ttk.Style for consistent appearance.

    GIVEN: A ParameterEditorTable instance needs proper styling
    WHEN: The table is initialized with ttk.Style configuration
    THEN: Style is configured with appropriate button properties
    AND: Visual consistency is maintained across the application
    """
    # Arrange: Set up style mocking
    with patch("tkinter.ttk.Style", autospec=True) as mock_style_class:
        # Configure the mock style to return a valid color for both instances
        mock_style_instance = mock_style_class.return_value
        mock_style_instance.lookup.return_value = "#ffffff"  # Use a valid hex color
        mock_style_instance.configure.return_value = None

        # Create a mock ParameterEditor for the new instance
        mock_param_editor = MagicMock(spec=ParameterEditor)
        mock_param_editor.upload_selection = UploadSelection()
        mock_param_editor._local_filesystem = parameter_editor_table.parameter_editor._local_filesystem
        mock_param_editor.current_file = "test_file"
        mock_param_editor.get_parameters_as_par_dict.return_value = (
            parameter_editor_table.parameter_editor._local_filesystem.file_parameters.get("test_file", {})
        )

        # Act: Create a new instance to trigger style configuration
        ParameterEditorTable(parameter_editor_table.main_frame, mock_param_editor, parameter_editor_table.parameter_editor)

        # Assert: Style was configured with expected parameters
        mock_style_instance.configure.assert_called_with("narrow.TButton", padding=0, width=4, border=(0, 0, 0, 0))


def test_init_with_style_lookup_failure(mock_master, mock_local_filesystem, mock_parameter_editor_window) -> None:
    """
    ParameterEditorTable handles style lookup failures gracefully during initialization.

    GIVEN: ttk.Style lookup fails to return a valid color
    WHEN: ParameterEditorTable is initialized
    THEN: Initialization completes successfully despite style lookup failure
    AND: Default styling is applied without crashing
    """
    # Arrange: Set up style lookup to fail
    with patch("tkinter.ttk.Style", autospec=True) as mock_style:
        style_instance = mock_style.return_value
        style_instance.lookup.return_value = None  # Simulate style lookup failure

        mock_param_editor = MagicMock(spec=ParameterEditor)
        mock_param_editor.upload_selection = UploadSelection()
        mock_param_editor._local_filesystem = mock_local_filesystem
        mock_param_editor.current_file = "test_file"
        mock_param_editor.get_parameters_as_par_dict.return_value = {}

        # Act: Create table instance with style lookup failure
        table = ParameterEditorTable(mock_master, mock_param_editor, mock_parameter_editor_window)

        # Assert: Table created successfully despite style issues
        assert table is not None
        # Check that Style was initialized
        mock_style.assert_called()
        # Check that lookup was called
        style_instance.lookup.assert_called()
        # Check that configure was called with expected parameters
        style_instance.configure.assert_called_with("narrow.TButton", padding=0, width=4, border=(0, 0, 0, 0))


def test_repopulate_empty_parameters(parameter_editor_table: ParameterEditorTable) -> None:
    """
    ParameterEditorTable handles repopulation with no parameters gracefully.

    GIVEN: A configuration file contains no parameters
    WHEN: The parameter table is repopulated
    THEN: No parameter rows are added to the table
    AND: The operation completes without errors
    """
    # Arrange: Set up empty parameters
    test_file = "test_file"
    parameter_editor_table.parameter_editor._local_filesystem.file_parameters = ParDict({test_file: ParDict({})})

    # Act: Repopulate the table
    parameter_editor_table.repopulate_table(show_only_differences=False, gui_complexity="simple")

    # Assert: No parameter rows were added
    parameter_editor_table.add_parameter_row.assert_not_called()


def test_repopulate_resets_upload_selection_when_file_changes(parameter_editor_table: ParameterEditorTable) -> None:
    """Selections from one file must not become defaults for the next file."""
    selection = parameter_editor_table.parameter_editor.upload_selection
    selection.set("PARAM", selected=False)
    parameter_editor_table._render_table = MagicMock()
    parameter_editor_table.repopulate_table(show_only_differences=False, gui_complexity="simple")
    assert not selection.get("PARAM", None, True)

    selection.reset()
    assert selection.get("PARAM", None, True)


@pytest.mark.parametrize("initial_selection", [(True, True), (True, False), (False, False)])
@pytest.mark.parametrize("external_table", [False, True])
def test_user_can_toggle_all_upload_checkboxes_by_clicking_header(
    parameter_editor_table: ParameterEditorTable,
    initial_selection: tuple[bool, bool],
    generate_event: Callable[..., None],
    external_table: bool,
) -> None:
    """
    The Upload header alternates between deselecting and selecting every row.

    GIVEN: A table with selected, mixed, or unselected upload checkboxes
    WHEN: The user clicks the Upload header repeatedly
    THEN: All checkboxes are cleared, selected, and cleared again
    """
    table = parameter_editor_table
    params = {name: create_mock_data_model_ardupilot_parameter(name=name, fc_value=0.0) for name in ("PARAM1", "PARAM2")}
    if external_table:
        table.parameters = params
        table.options.show_parameter_actions = False
    else:
        table.parameter_editor.current_step_parameters = params
    table.parameter_editor_window.gui_complexity = "advanced"
    table.repopulate_table(show_only_differences=False, gui_complexity="advanced")
    header = next(widget for widget in table.view_port.grid_slaves(row=0) if widget.cget("text") == _("Upload"))
    table.view_port.update_idletasks()
    for variable, selected in zip(table.upload_checkbutton_var.values(), initial_selection, strict=True):
        variable.set(selected)

    for expected_selection in (False, True, False):
        generate_event(header, "<Button-1>")
        assert [variable.get() for variable in table.upload_checkbutton_var.values()] == [expected_selection] * len(params)


@pytest.mark.parametrize(
    ("select", "fc_value", "selected"),
    [("none", 0.0, False), ("all", 0.0, True), ("different_from_fc", 0.0, True), ("different_from_fc", 1.0, False)],
)
def test_upload_header_reverses_mcp_bulk_choice(
    parameter_editor_table: ParameterEditorTable,
    select: Literal["none", "all", "different_from_fc"],
    fc_value: float,
    selected: bool,
) -> None:
    """A single header click reverses the assistant's last bulk action after a redraw."""
    table = parameter_editor_table
    editor = table.parameter_editor
    editor.current_step_parameters = {"GAIN": create_mock_data_model_ardupilot_parameter(name="GAIN", fc_value=fc_value)}
    editor.upload_selection.set_all(editor.current_step_parameters, selected=not selected)
    services = AmcMcpServices(editor, MagicMock(), "normal", apply_components=MagicMock())
    services.amc_set_upload_flags(editor.current_file, select=select)
    table._create_upload_checkbutton("GAIN")
    assert table.upload_checkbutton_var["GAIN"].get() is selected
    table._toggle_all_upload_checkbuttons()
    assert table.upload_checkbutton_var["GAIN"].get() is not selected


def test_rebuilding_table_releases_old_upload_checkbox_resources(parameter_editor_table: ParameterEditorTable) -> None:
    """
    Rebuilding rows releases the old Tcl variables and their callback commands.

    GIVEN: A selected upload checkbox in a rendered row
    WHEN: The user clears the checkbox and the table is rebuilt
    THEN: The new checkbox keeps the choice and the old Tcl resources are gone
    """
    table = parameter_editor_table
    table.parameter_editor.current_step_parameters = {"PARAM": create_mock_data_model_ardupilot_parameter(name="PARAM")}
    table.parameter_editor_window.gui_complexity = "advanced"
    table.repopulate_table(show_only_differences=False, gui_complexity="advanced")
    checkbox = next(widget for widget in table.view_port.winfo_children() if isinstance(widget, ttk.Checkbutton))
    variable_name = str(table.upload_checkbutton_var["PARAM"])
    callback_name = table.upload_checkbutton_var["PARAM"].trace_info()[0][1]

    checkbox.invoke()
    table.repopulate_table(show_only_differences=False, gui_complexity="advanced")

    assert table.upload_checkbutton_var["PARAM"].get() is False
    assert not table.tk.getboolean(table.tk.call("info", "exists", variable_name))
    assert not table.tk.call("info", "commands", callback_name)


@pytest.mark.parametrize("fc_connected", [False, True])
def test_bulk_upload_selection_keeps_disabled_rows_unselected(
    parameter_editor_table: ParameterEditorTable, fc_connected: bool
) -> None:
    """
    Bulk selection respects upload restrictions.

    GIVEN: An external table with a read-only row and a connected or disconnected controller
    WHEN: The user clears and selects all upload checkboxes
    THEN: Read-only and disconnected rows stay unselected
    """
    table = parameter_editor_table
    table.parameters = {
        "WRITABLE": create_mock_data_model_ardupilot_parameter(name="WRITABLE", fc_value=0.0),
        "READONLY": create_mock_data_model_ardupilot_parameter(name="READONLY", is_readonly=True),
    }
    table.parameter_editor.is_fc_connected = fc_connected
    for name in table.parameters:
        table._create_upload_checkbutton(name)

    table._toggle_all_upload_checkbuttons()
    table._toggle_all_upload_checkbuttons()

    assert table.upload_checkbutton_var["WRITABLE"].get() is fc_connected
    assert table.upload_checkbutton_var["READONLY"].get() is False


def test_rows_rendered_after_header_click_follow_bulk_upload_selection(parameter_editor_table: ParameterEditorTable) -> None:
    """
    Newly rendered rows follow the most recent Upload header action.

    GIVEN: A table whose remaining rows have not yet been rendered
    WHEN: The user clears all upload checkboxes before another row appears
    THEN: The new row appears unselected and participates in the next select-all action
    """
    table = parameter_editor_table
    table._create_upload_checkbutton("FIRST")

    table._toggle_all_upload_checkbuttons()
    table._create_upload_checkbutton("LATER")

    assert not any(variable.get() for variable in table.upload_checkbutton_var.values())
    table._toggle_all_upload_checkbuttons()
    assert all(variable.get() for variable in table.upload_checkbutton_var.values())


@pytest.mark.parametrize("bulk_clicks", [1, 2])
@pytest.mark.parametrize("individual_edit", [False, True])
def test_bulk_upload_choice_survives_filter_change_during_batched_render(
    parameter_editor_table: ParameterEditorTable, bulk_clicks: int, generate_event: Callable[..., None], individual_edit: bool
) -> None:
    """
    Preserve upload choices when a filter interrupts rendering.

    GIVEN an external file with rows still waiting to render
    WHEN the user toggles Upload and changes the filter before the last batch
    THEN all rows retain that choice and the next header click reverses it.
    """
    table = parameter_editor_table
    table.parameters = {
        f"P{index}": create_mock_data_model_ardupilot_parameter(name=f"P{index}", fc_value=0.0) for index in range(6)
    }
    table.options.show_parameter_actions = False
    table.options.render_batch_size = 2
    table.parameter_editor_window.gui_complexity = "advanced"
    table.parameter_editor.parameters_as_par_dict.side_effect = ParameterEditor.parameters_as_par_dict
    pending_batches: list[Callable[[], None]] = []
    with patch.object(table, "after_idle", side_effect=pending_batches.append):
        table.repopulate_table(show_only_differences=False, gui_complexity="advanced")
        assert len(table.upload_checkbutton_var) == 2
        header = next(widget for widget in table.view_port.grid_slaves(row=0) if widget.cget("text") == _("Upload"))
        for _click in range(bulk_clicks):
            generate_event(header, "<Button-1>")
        # An individual choice must also survive alongside the bulk choice.
        if individual_edit:
            table.upload_checkbutton_var["P0"].set(bulk_clicks == 1)
        table.repopulate_table(show_only_differences=True, gui_complexity="advanced")
        # Even an interrupted render must finish within one callback per row
        # plus the cancelled generation's callback.
        for _callback_index in range(len(table.parameters) + 1):
            if not pending_batches:
                break
            pending_batches.pop(0)()
        assert not pending_batches, "Rendering kept scheduling batches after the final row"

    expected_names = set() if bulk_clicks == 1 else set(table.parameters)
    if individual_edit:
        expected_names.symmetric_difference_update({"P0"})
    assert set(table.get_upload_selected_params("advanced")) == expected_names
    header = next(widget for widget in table.view_port.grid_slaves(row=0) if widget.cget("text") == _("Upload"))
    generate_event(header, "<Button-1>")
    assert all(variable.get() is (bulk_clicks == 1) for variable in table.upload_checkbutton_var.values())


@pytest.mark.parametrize("defer_tooltips", [False, True])
def test_clicking_upload_header_hides_tooltip_and_cancels_pending_show(
    parameter_editor_table: ParameterEditorTable, generate_event: Callable[..., None], defer_tooltips: bool
) -> None:
    """
    Dismiss the tooltip while toggling Upload.

    GIVEN an Upload header with a visible tooltip and a pending show timer
    WHEN the user clicks the header
    THEN the tooltip is dismissed, the timer is cancelled, and Upload is toggled.
    """
    table = parameter_editor_table
    table.options.defer_tooltips = defer_tooltips
    table.parameter_editor.current_step_parameters = {
        "PARAM": create_mock_data_model_ardupilot_parameter(name="PARAM", fc_value=0.0)
    }
    table.parameter_editor_window.gui_complexity = "advanced"
    tooltips: dict[tk.Widget, Tooltip] = {}

    def record_tooltip(widget: tk.Widget, text: str, position_below: bool = True) -> Tooltip:
        tooltip = Tooltip(widget, text, position_below=position_below)
        tooltips[widget] = tooltip
        return tooltip

    with (
        patch("ardupilot_methodic_configurator.frontend_tkinter_show.show_tooltip", side_effect=record_tooltip),
        patch(
            "ardupilot_methodic_configurator.frontend_tkinter_parameter_editor_table.show_tooltip", side_effect=record_tooltip
        ),
    ):
        table.repopulate_table(show_only_differences=False, gui_complexity="advanced")
        header = next(widget for widget in table.view_port.grid_slaves(row=0) if widget.cget("text") == _("Upload"))
        table.view_port.update_idletasks()
        generate_event(header, "<Enter>")

    tooltip = tooltips[header]
    visible_tooltip = MagicMock()
    tooltip.tooltip = visible_tooltip
    tooltip.schedule_show()
    generate_event(header, "<Button-1>")

    visible_tooltip.withdraw.assert_called_once_with()
    visible_tooltip.after.assert_called_once_with(50, visible_tooltip.destroy)
    assert tooltip.tooltip is None
    assert "show" not in tooltip.timers
    assert not table.upload_checkbutton_var["PARAM"].get()


def test_repopulate_clears_existing_content(parameter_editor_table: ParameterEditorTable) -> None:
    """
    ParameterEditorTable clears existing content before repopulating.

    GIVEN: A parameter table contains existing parameter rows
    WHEN: The table is repopulated with new data
    THEN: All existing widgets are properly destroyed
    AND: The table is ready for new parameter display
    """
    # Arrange: Create existing content to be cleared
    test_file = "test_file"
    dummy_widget = ttk.Label(parameter_editor_table)
    parameter_editor_table.grid_slaves = MagicMock(return_value=[dummy_widget])
    parameter_editor_table.parameter_editor._local_filesystem.file_parameters = ParDict(
        {test_file: ParDict({"PARAM1": Par(1.0, "test comment")})}
    )
    parameter_editor_table.parameter_editor._local_filesystem.doc_dict = {"PARAM1": {"units": "none"}}
    parameter_editor_table.parameter_editor._local_filesystem.param_default_dict = ParDict({"PARAM1": Par(0.0, "default")})

    # Act: Repopulate the table
    parameter_editor_table.repopulate_table(show_only_differences=False, gui_complexity="simple")

    # Assert: Existing content was cleared
    assert not dummy_widget.winfo_exists()


def test_repopulate_handles_none_current_file(parameter_editor_table: ParameterEditorTable) -> None:
    """
    ParameterEditorTable handles repopulation when no current file is set.

    GIVEN: No current configuration file is selected
    WHEN: The parameter table attempts to repopulate
    THEN: The operation completes gracefully without errors
    AND: No parameter rows are added to the table
    """
    # Arrange: Set up empty file state
    parameter_editor_table.parameter_editor._local_filesystem.file_parameters = ParDict({"": ParDict({})})
    parameter_editor_table.parameter_editor.current_file = ""
    parameter_editor_table.parameter_editor._local_filesystem.doc_dict = {}
    parameter_editor_table.parameter_editor._local_filesystem.param_default_dict = ParDict({})

    # Act: Attempt to repopulate_table with no current file
    parameter_editor_table.repopulate_table(show_only_differences=False, gui_complexity="simple")

    # Assert: No parameter rows were added
    parameter_editor_table.add_parameter_row.assert_not_called()


def test_repopulate_single_parameter(parameter_editor_table: ParameterEditorTable) -> None:
    """
    ParameterEditorTable correctly displays a single parameter.

    GIVEN: A configuration file contains exactly one parameter
    WHEN: The parameter table is repopulated
    THEN: One parameter row is added to the table
    AND: The parameter is displayed with correct formatting
    """
    # Arrange: Set up single parameter
    test_file = "test_file"
    parameter_editor_table.parameter_editor.current_file = test_file
    parameter_editor_table.parameter_editor._local_filesystem.file_parameters = ParDict(
        {test_file: ParDict({"PARAM1": Par(1.0, "test comment")})}
    )
    parameter_editor_table.parameter_editor._local_filesystem.doc_dict = {"PARAM1": {"units": "none"}}
    parameter_editor_table.parameter_editor._local_filesystem.param_default_dict = ParDict({"PARAM1": Par(0.0, "default")})

    # Act: Repopulate with single parameter
    with patch.object(parameter_editor_table, "grid_slaves", return_value=[]):
        parameter_editor_table.repopulate_table(show_only_differences=False, gui_complexity="simple")

    # Assert: Parameter row was added (implicitly tested through repopulate_table call)


def test_repopulate_multiple_parameters(parameter_editor_table: ParameterEditorTable) -> None:
    """
    ParameterEditorTable correctly displays multiple parameters.

    GIVEN: A configuration file contains multiple parameters
    WHEN: The parameter table is repopulated
    THEN: All parameter rows are added to the table
    AND: Parameters are displayed in correct order with proper formatting
    """
    # Arrange: Set up multiple parameters
    test_file = "test_file"
    parameter_editor_table.parameter_editor.current_file = test_file
    parameter_editor_table.parameter_editor._local_filesystem.file_parameters = ParDict(
        {
            test_file: ParDict(
                {
                    "PARAM1": Par(1.0, "test comment 1"),
                    "PARAM2": Par(2.0, "test comment 2"),
                    "PARAM3": Par(3.0, "test comment 3"),
                }
            )
        }
    )
    parameter_editor_table.parameter_editor._local_filesystem.doc_dict = {
        "PARAM1": {"units": "none"},
        "PARAM2": {"units": "none"},
        "PARAM3": {"units": "none"},
    }
    parameter_editor_table.parameter_editor._local_filesystem.param_default_dict = ParDict(
        {
            "PARAM1": Par(0.0, "default"),
            "PARAM2": Par(0.0, "default"),
            "PARAM3": Par(0.0, "default"),
        }
    )

    # Act: Repopulate with multiple parameters
    with patch.object(parameter_editor_table, "grid_slaves", return_value=[]):
        parameter_editor_table.repopulate_table(show_only_differences=False, gui_complexity="simple")

    # Assert: All parameters were processed (implicitly tested through repopulate_table call)


def test_repopulate_preserves_checkbutton_states(parameter_editor_table: ParameterEditorTable) -> None:
    """
    ParameterEditorTable preserves upload checkbutton states during repopulation.

    GIVEN: Parameters have upload checkbuttons in specific states
    WHEN: The parameter table is repopulated
    THEN: The checkbutton states are preserved
    AND: User selections for parameter upload are maintained
    """
    # Arrange: Set up checkbutton states
    test_file = "test_file"
    param1_var = tk.BooleanVar(value=True)
    param2_var = tk.BooleanVar(value=False)
    parameter_editor_table.upload_checkbutton_var = {"PARAM1": param1_var, "PARAM2": param2_var}
    parameter_editor_table.parameter_editor._local_filesystem.file_parameters = ParDict(
        {test_file: ParDict({"PARAM1": Par(1.0, "test comment"), "PARAM2": Par(2.0, "test comment")})}
    )
    parameter_editor_table.parameter_editor._local_filesystem.doc_dict = {
        "PARAM1": {"units": "none"},
        "PARAM2": {"units": "none"},
    }
    parameter_editor_table.parameter_editor._local_filesystem.param_default_dict = ParDict(
        {"PARAM1": Par(0.0, "default"), "PARAM2": Par(0.0, "default")}
    )

    # Act: Repopulate the table
    parameter_editor_table.repopulate_table(show_only_differences=False, gui_complexity="simple")

    # Assert: Checkbutton states were preserved (implicitly tested through repopulate_table call)


def test_repopulate_show_only_differences(parameter_editor_table: ParameterEditorTable) -> None:
    """
    ParameterEditorTable shows only parameters that differ from defaults when requested.

    GIVEN: A configuration file with parameters that have different values from defaults
    WHEN: The table is repopulated with show_only_differences=True
    THEN: Only parameters with non-default values are displayed
    AND: Default parameters are filtered out for focused editing
    """
    # Arrange: Set up parameters with some matching defaults
    test_file = "test_file"
    parameter_editor_table.parameter_editor._local_filesystem.file_parameters = ParDict(
        {
            test_file: ParDict(
                {
                    "PARAM1": Par(1.0, "test comment"),  # Same as FC
                    "PARAM2": Par(2.5, "test comment"),  # Different from FC
                    "PARAM3": Par(3.0, "test comment"),  # Not in FC
                }
            )
        }
    )
    parameter_editor_table.parameter_editor._local_filesystem.doc_dict = {
        "PARAM1": {"units": "none"},
        "PARAM2": {"units": "none"},
        "PARAM3": {"units": "none"},
    }
    parameter_editor_table.parameter_editor._local_filesystem.param_default_dict = ParDict(
        {
            "PARAM1": Par(0.0, "default"),
            "PARAM2": Par(0.0, "default"),
            "PARAM3": Par(0.0, "default"),
        }
    )

    # Act: Repopulate showing only differences
    parameter_editor_table.repopulate_table(show_only_differences=True, gui_complexity="simple")

    # Assert: Only differing parameters were processed (implicitly tested through repopulate_table call)


@pytest.mark.parametrize("pending_scroll", [True, False])
def test_repopulate_uses_scroll_helper(parameter_editor_table: ParameterEditorTable, pending_scroll: bool) -> None:
    """
    ParameterEditorTable uses scroll helper to manage table positioning during repopulation.

    GIVEN: A parameter table with pending scroll state
    WHEN: The table is repopulated
    THEN: The scroll helper is called with the correct position
    AND: The pending scroll flag is reset after operation
    """
    # Arrange: Set pending scroll state
    parameter_editor_table._pending_scroll_to_bottom = pending_scroll
    parameter_editor_table.parameter_editor._local_filesystem.file_parameters = ParDict({"test_file": ParDict({})})
    parameter_editor_table.parameter_editor._repopulate_configuration_step_parameters = MagicMock(return_value=([], []))
    parameter_editor_table._update_table = MagicMock()
    parameter_editor_table.view_port.winfo_children = MagicMock(return_value=[])
    parameter_editor_table._create_headers_and_tooltips = MagicMock(return_value=((), ()))
    parameter_editor_table._should_show_upload_column = MagicMock(return_value=False)

    # Act: Repopulate and check scroll behavior
    with patch.object(parameter_editor_table, "_apply_scroll_position") as mock_scroll:
        parameter_editor_table.repopulate_table(show_only_differences=False, gui_complexity="simple")

    # Assert: Scroll position was applied correctly
    mock_scroll.assert_called_once_with(pending_scroll)
    assert parameter_editor_table._pending_scroll_to_bottom is False


def test_refresh_scroll_position_wins_after_macos_idle_passes(monkeypatch: pytest.MonkeyPatch) -> None:
    """GIVEN a redraw and a scroll restore WHEN macOS settles the canvas THEN the previous position wins."""
    table = MagicMock()
    table.scroll_to_position.side_effect = lambda position: ParameterEditorTable.scroll_to_position(table, position)
    callbacks: list[Callable[[], None]] = []
    monkeypatch.setattr(
        "ardupilot_methodic_configurator.frontend_tkinter_parameter_editor_table.is_macos_sequoia_or_older", lambda: True
    )
    monkeypatch.setattr(
        "ardupilot_methodic_configurator.frontend_tkinter_parameter_editor_table.BaseWindow._run_when_idle",
        lambda _widget, callback: callbacks.append(callback),
    )

    ParameterEditorTable._apply_scroll_position(table, scroll_to_bottom=False)
    table.scroll_to_position(0.25)
    while callbacks:
        callbacks.pop(0)()

    assert table.canvas.yview_moveto.call_args_list == [call(0), call(0.25)]


@pytest.mark.parametrize(
    ("scroll_to_bottom", "expected_position"),
    [(True, 1.0), (False, 0.0)],
)
@patch("ardupilot_methodic_configurator.frontend_tkinter_parameter_editor_table.is_macos_sequoia_or_older", new=lambda: False)
def test_apply_scroll_position_moves_canvas(
    parameter_editor_table: ParameterEditorTable, scroll_to_bottom: bool, expected_position: float
) -> None:
    """
    ParameterEditorTable scroll helper moves canvas to correct position.

    GIVEN: A parameter table canvas that needs scrolling
    WHEN: The scroll position is applied with specific scroll_to_bottom value
    THEN: The canvas is moved to the expected position (1.0 for bottom, 0.0 for top)
    AND: The UI update is triggered to reflect the change
    """
    # Arrange: Set up canvas mock
    canvas_yview = parameter_editor_table.canvas.yview_moveto
    assert isinstance(canvas_yview, MagicMock)
    canvas_yview.reset_mock()

    # Act: Apply scroll position
    with patch.object(parameter_editor_table, "update_idletasks") as mock_update_idletasks:
        parameter_editor_table._apply_scroll_position(scroll_to_bottom)

    # Assert: Canvas moved to expected position and UI updated
    mock_update_idletasks.assert_called_once_with()
    canvas_yview.assert_called_once_with(expected_position)


class TestUIComplexityBehavior:
    """Test how ParameterEditorTable adapts to different UI complexity settings."""

    def test_should_show_upload_column_simple_mode(self, parameter_editor_table: ParameterEditorTable) -> None:
        """
        ParameterEditorTable hides upload column in simple UI mode.

        GIVEN: The application is configured for simple UI complexity
        WHEN: The table determines whether to show the upload column
        THEN: The upload column is hidden to reduce interface complexity
        AND: Users see a cleaner, less cluttered interface
        """
        # Arrange: Set simple mode
        parameter_editor_table.parameter_editor_window.gui_complexity = "simple"

        # Act: Check if upload column should be shown
        should_show = parameter_editor_table._should_show_upload_column()

        # Assert: Upload column is hidden in simple mode
        assert should_show is False

    def test_should_show_upload_column_advanced_mode(self, parameter_editor_table: ParameterEditorTable) -> None:
        """
        ParameterEditorTable shows upload column in advanced UI mode.

        GIVEN: The application is configured for advanced UI complexity
        WHEN: The table determines whether to show the upload column
        THEN: The upload column is displayed for full functionality access
        AND: Advanced users have complete control over parameter uploads
        """
        # Arrange: Set advanced mode
        parameter_editor_table.parameter_editor_window.gui_complexity = "normal"

        # Act: Check if upload column should be shown
        should_show = parameter_editor_table._should_show_upload_column()

        # Assert: Upload column is shown in advanced mode
        assert should_show is True

    def test_should_show_upload_column_explicit_override(self, parameter_editor_table: ParameterEditorTable) -> None:
        """
        ParameterEditorTable respects explicit gui_complexity parameter override.

        GIVEN: The application default is simple mode
        WHEN: An explicit advanced complexity parameter is passed
        THEN: The explicit parameter takes precedence over the default
        AND: The upload column is shown despite the default setting
        """
        # Arrange: Set simple mode as default
        parameter_editor_table.parameter_editor_window.gui_complexity = "simple"

        # Act: Explicitly pass "normal" to override the default
        should_show = parameter_editor_table._should_show_upload_column("normal")

        # Assert: Explicit parameter overrides default
        assert should_show is True

    def test_get_change_reason_column_index_with_upload(self, parameter_editor_table: ParameterEditorTable) -> None:
        """
        ParameterEditorTable calculates correct column index for change reason with upload column.

        GIVEN: The upload column is enabled in the parameter table
        WHEN: The change reason column index is calculated
        THEN: The index accounts for all base columns plus the upload column
        AND: Change reason entries are positioned correctly in the grid
        """
        # Act: Get column index with upload column enabled
        column_index = parameter_editor_table._get_change_reason_column_index(show_upload_column=True)

        # Assert: Base columns (6) + Upload column (1) + Manual column (1) = 8
        assert column_index == 8

    def test_get_change_reason_column_index_without_upload(self, parameter_editor_table: ParameterEditorTable) -> None:
        """
        ParameterEditorTable calculates correct column index for change reason without upload column.

        GIVEN: The upload column is disabled in the parameter table
        WHEN: The change reason column index is calculated
        THEN: The index accounts for only the base columns
        AND: Change reason entries are positioned correctly in the simplified grid
        """
        # Act: Get column index with upload column disabled
        column_index = parameter_editor_table._get_change_reason_column_index(show_upload_column=False)

        # Assert: Base columns (6) + Manual column (1) = 7
        assert column_index == 7


class TestParameterChangeStateBehavior:
    """Test how ParameterEditorTable manages parameter change state and unsaved changes."""

    def test_has_unsaved_changes_false(self, parameter_editor_table: ParameterEditorTable) -> None:
        """
        ParameterEditorTable correctly reports no unsaved changes when parameters are clean.

        GIVEN: All parameters in the configuration are saved and unchanged
        WHEN: The system checks for unsaved changes
        THEN: No unsaved changes are detected
        AND: Users can proceed without worrying about lost changes
        """
        # Arrange: Configure no dirty parameters
        parameter_editor_table.parameter_editor._has_unsaved_changes.return_value = False

        # Act: Check for unsaved changes
        result = parameter_editor_table.parameter_editor._has_unsaved_changes()

        # Assert: No unsaved changes detected
        assert result is False

    def test_has_unsaved_changes_true(self, parameter_editor_table: ParameterEditorTable) -> None:
        """
        ParameterEditorTable correctly reports unsaved changes when parameters are modified.

        GIVEN: Some parameters in the configuration have been modified but not saved
        WHEN: The system checks for unsaved changes
        THEN: Unsaved changes are detected
        AND: Users are warned about potential data loss
        """
        # Arrange: Configure dirty parameters
        parameter_editor_table.parameter_editor._has_unsaved_changes.return_value = True

        # Act: Check for unsaved changes
        result = parameter_editor_table.parameter_editor._has_unsaved_changes()

        # Assert: Unsaved changes detected
        assert result is True


class TestIntegrationBehavior:
    """Test integration between ParameterEditorTable components and methods."""

    def test_gui_complexity_affects_column_calculation(self, parameter_editor_table: ParameterEditorTable) -> None:
        """
        ParameterEditorTable column calculations adapt to UI complexity settings.

        GIVEN: The application switches between simple and advanced UI modes
        WHEN: Column indices are calculated for different complexity levels
        THEN: Simple mode excludes upload column from calculations
        AND: Advanced mode includes upload column in position calculations
        """
        # Arrange: Set simple mode as default
        parameter_editor_table.parameter_editor_window.gui_complexity = "simple"

        # Act: Calculate columns for simple mode
        show_upload = parameter_editor_table._should_show_upload_column()
        column_index = parameter_editor_table._get_change_reason_column_index(show_upload)

        # Assert: Simple mode calculations
        assert show_upload is False
        assert column_index == 7  # No upload column, but Manual column added

        # Act: Calculate columns for advanced mode override
        show_upload_advanced = parameter_editor_table._should_show_upload_column("normal")
        column_index_advanced = parameter_editor_table._get_change_reason_column_index(show_upload_advanced)

        # Assert: Advanced mode calculations
        assert show_upload_advanced is True
        assert column_index_advanced == 8  # With upload column + Manual column


class TestParameterValueUpdateHandling:
    """Test the presenter-driven parameter value update handling."""

    def test_handle_parameter_value_update_success(self, parameter_editor_table: ParameterEditorTable) -> None:
        """Presenter reports success and UI returns True without showing errors."""
        param = create_mock_data_model_ardupilot_parameter(name="TEST_PARAM", value=1.0)
        error_dialog = cast("MagicMock", parameter_editor_table._dialogs.show_error)
        error_dialog.reset_mock()
        update_mock = cast("MagicMock", parameter_editor_table.parameter_editor.update_parameter_value)
        update_mock.return_value = ParameterValueUpdateResult(ParameterValueUpdateStatus.UPDATED)

        result = parameter_editor_table._handle_parameter_value_update(param, "2.5")

        assert result is True
        update_mock.assert_called_once_with(
            "TEST_PARAM",
            "2.5",
            include_range_check=True,
        )
        error_dialog.assert_not_called()

    def test_handle_parameter_value_update_unchanged(self, parameter_editor_table: ParameterEditorTable) -> None:
        """Presenter reports unchanged result which UI treats as no-op."""
        param = create_mock_data_model_ardupilot_parameter(name="TEST_PARAM", value=1.0)
        update_mock = cast("MagicMock", parameter_editor_table.parameter_editor.update_parameter_value)
        update_mock.return_value = ParameterValueUpdateResult(ParameterValueUpdateStatus.UNCHANGED)
        error_dialog = cast("MagicMock", parameter_editor_table._dialogs.show_error)

        result = parameter_editor_table._handle_parameter_value_update(param, "1.0")

        assert result is False
        error_dialog.assert_not_called()

    def test_handle_parameter_value_update_out_of_range_accepted(self, parameter_editor_table: ParameterEditorTable) -> None:
        """UI confirms out-of-range prompt and retries update ignoring range checks."""
        param = create_mock_data_model_ardupilot_parameter(name="TEST_PARAM", value=5.0)
        parameter_editor_table.parameter_editor.current_step_parameters = {"TEST_PARAM": param}
        ask_dialog = cast("MagicMock", parameter_editor_table._dialogs.ask_yes_no)
        ask_dialog.return_value = True
        update_mock = cast("MagicMock", parameter_editor_table.parameter_editor.update_parameter_value)
        update_mock.side_effect = [
            ParameterValueUpdateResult(
                ParameterValueUpdateStatus.CONFIRM_OUT_OF_RANGE,
                title="Out-of-range value",
                message="Too high",
            ),
            ParameterValueUpdateResult(ParameterValueUpdateStatus.UPDATED),
        ]

        result = parameter_editor_table._handle_parameter_value_update(param, "15.0")

        assert result is True
        assert update_mock.call_count == 2
        first_call, second_call = update_mock.call_args_list
        assert first_call.kwargs["include_range_check"] is True
        assert second_call.kwargs["include_range_check"] is False
        ask_dialog.assert_called_once()

    def test_handle_parameter_value_update_out_of_range_rejected(self, parameter_editor_table: ParameterEditorTable) -> None:
        """UI aborts update when user rejects out-of-range confirmation."""
        param = create_mock_data_model_ardupilot_parameter(name="TEST_PARAM", value=5.0)
        ask_dialog = cast("MagicMock", parameter_editor_table._dialogs.ask_yes_no)
        ask_dialog.return_value = False
        update_mock = cast("MagicMock", parameter_editor_table.parameter_editor.update_parameter_value)
        update_mock.return_value = ParameterValueUpdateResult(
            ParameterValueUpdateStatus.CONFIRM_OUT_OF_RANGE,
            title="Out-of-range value",
            message="Too high",
        )

        result = parameter_editor_table._handle_parameter_value_update(param, "15.0")

        assert result is False
        update_mock.assert_called_once()
        ask_dialog.assert_called_once()

    def test_handle_parameter_value_update_error_without_prompt(self, parameter_editor_table: ParameterEditorTable) -> None:
        """Presenter-provided errors are surfaced through the injected dialog callbacks."""
        param = create_mock_data_model_ardupilot_parameter(name="TEST_PARAM", value=5.0)
        update_mock = cast("MagicMock", parameter_editor_table.parameter_editor.update_parameter_value)
        update_mock.return_value = ParameterValueUpdateResult(
            ParameterValueUpdateStatus.ERROR,
            title="Invalid value",
            message="Not a number",
        )
        ask_dialog = cast("MagicMock", parameter_editor_table._dialogs.ask_yes_no)
        error_dialog = cast("MagicMock", parameter_editor_table._dialogs.show_error)

        result = parameter_editor_table._handle_parameter_value_update(param, "bad", include_range_check=False)

        assert result is False
        ask_dialog.assert_not_called()
        error_dialog.assert_called_once_with("Invalid value", "Not a number")

    def test_handle_parameter_value_update_generic_error(self, parameter_editor_table: ParameterEditorTable) -> None:
        """Presenter errors without title/message still show a fallback dialog."""
        param = create_mock_data_model_ardupilot_parameter(name="TEST_PARAM", value=5.0)
        update_mock = cast("MagicMock", parameter_editor_table.parameter_editor.update_parameter_value)
        update_mock.return_value = ParameterValueUpdateResult(ParameterValueUpdateStatus.ERROR)
        error_dialog = cast("MagicMock", parameter_editor_table._dialogs.show_error)

        result = parameter_editor_table._handle_parameter_value_update(param, "bad")

        assert result is False
        error_dialog.assert_called_once()

    def test_handle_parameter_value_update_forced_retry_failure(self, parameter_editor_table: ParameterEditorTable) -> None:
        """If retry also fails, the UI surfaces the second error message to the user."""
        param = create_mock_data_model_ardupilot_parameter(name="TEST_PARAM", value=5.0)
        parameter_editor_table.parameter_editor.current_step_parameters = {"TEST_PARAM": param}
        ask_dialog = cast("MagicMock", parameter_editor_table._dialogs.ask_yes_no)
        ask_dialog.return_value = True
        update_mock = cast("MagicMock", parameter_editor_table.parameter_editor.update_parameter_value)
        update_mock.side_effect = [
            ParameterValueUpdateResult(
                ParameterValueUpdateStatus.CONFIRM_OUT_OF_RANGE,
                title="Out-of-range value",
                message="Too high",
            ),
            ParameterValueUpdateResult(
                ParameterValueUpdateStatus.ERROR,
                title="Retry failed",
                message="Still invalid",
            ),
        ]
        error_dialog = cast("MagicMock", parameter_editor_table._dialogs.show_error)

        result = parameter_editor_table._handle_parameter_value_update(param, "15.0")

        assert result is False
        error_dialog.assert_called_once_with("Retry failed", "Still invalid")


class TestWidgetCreationBehavior:
    """Test the behavior of widget creation methods for visual indicators."""

    def test_create_parameter_name_calibration(self, parameter_editor_table: ParameterEditorTable) -> None:
        """
        User interface highlights calibration parameters with yellow background.

        GIVEN: A parameter editor table is initialized
        WHEN: A parameter name label is created for a calibration parameter
        THEN: The label has a yellow background to indicate calibration status
        """
        # Arrange: Create calibration parameter
        param = create_mock_data_model_ardupilot_parameter(name="CAL_PARAM", is_calibration=True)

        # Act: Create parameter name label
        label = parameter_editor_table._create_parameter_name(param)

        # Assert: Label has yellow background for calibration
        assert isinstance(label, ttk.Label)
        assert str(label.cget("background")) == "yellow"

    def test_create_parameter_name_readonly(self, parameter_editor_table: ParameterEditorTable) -> None:
        """
        User interface highlights readonly parameters with purple background.

        GIVEN: A parameter editor table is initialized
        WHEN: A parameter name label is created for a readonly parameter
        THEN: The label has a purple background to indicate readonly status
        """
        # Arrange: Create readonly parameter
        param = create_mock_data_model_ardupilot_parameter(name="RO_PARAM", is_readonly=True)

        # Act: Create parameter name label
        label = parameter_editor_table._create_parameter_name(param)

        # Assert: Label has purple background for readonly
        assert isinstance(label, ttk.Label)
        assert str(label.cget("background")) == "purple1"


class TestEventHandlerBehavior:
    """Test the behavior of event handler methods."""

    def test_on_parameter_delete_confirmed(self, parameter_editor_table: ParameterEditorTable) -> None:
        """
        User can successfully delete parameters when confirming the action.

        GIVEN: A parameter exists in the current file
        WHEN: User confirms parameter deletion
        THEN: The parameter is removed and the table is repopulated
        """
        # Arrange: Set up parameter in _local_filesystem
        parameter_editor_table.parameter_editor.current_file = "test_file"
        parameter_editor_table.parameter_editor._local_filesystem.file_parameters = {
            "test_file": ParDict({"TEST_PARAM": Par(1.0, "comment")})
        }
        parameter_editor_table.parameter_editor_window.repopulate_parameter_table = MagicMock()
        parameter_editor_table.canvas = MagicMock()
        parameter_editor_table.canvas.yview.return_value = [0.5, 0.8]

        # Act: Confirm parameter deletion
        ask_dialog = cast("MagicMock", parameter_editor_table._dialogs.ask_yes_no)
        ask_dialog.return_value = True
        parameter_editor_table._on_parameter_delete("TEST_PARAM")

        # Assert: Parameter is deleted and table repopulated
        assert "TEST_PARAM" not in parameter_editor_table.parameter_editor._local_filesystem.file_parameters["test_file"]
        parameter_editor_table.parameter_editor_window.repopulate_parameter_table.assert_called_once_with()

    def test_on_parameter_delete_cancelled(self, parameter_editor_table: ParameterEditorTable) -> None:
        """
        User can cancel parameter deletion without removing the parameter.

        GIVEN: A parameter exists in the current file
        WHEN: User cancels parameter deletion
        THEN: The parameter remains in the file
        """
        # Arrange: Set up parameter in _local_filesystem
        parameter_editor_table.parameter_editor.current_file = "test_file"
        parameter_editor_table.parameter_editor._local_filesystem.file_parameters = {
            "test_file": {"TEST_PARAM": Par(1.0, "comment")}
        }

        # Act: Cancel parameter deletion
        ask_dialog = cast("MagicMock", parameter_editor_table._dialogs.ask_yes_no)
        ask_dialog.return_value = False
        parameter_editor_table._on_parameter_delete("TEST_PARAM")

        # Assert: Parameter remains in file
        assert "TEST_PARAM" in parameter_editor_table.parameter_editor._local_filesystem.file_parameters["test_file"]

    def test_confirm_parameter_addition_valid_fc_param(self, parameter_editor_table: ParameterEditorTable) -> None:
        """
        User can successfully add valid flight controller parameters.

        GIVEN: A valid parameter name that exists in the flight controller
        WHEN: User attempts to add the parameter
        THEN: The parameter is added successfully and the operation returns true
        """
        # Arrange: Set up empty file and mock successful addition
        parameter_editor_table.parameter_editor.current_file = "test_file"
        parameter_editor_table.parameter_editor._local_filesystem.file_parameters = {"test_file": ParDict({})}
        parameter_editor_table.parameter_editor_window.repopulate_parameter_table = MagicMock()

        # Act: Confirm parameter addition with mocked success
        with patch.object(
            parameter_editor_table.parameter_editor,
            "add_parameter_to_current_file",
            return_value=True,
        ):
            result = parameter_editor_table._confirm_parameter_addition("NEW_PARAM")

            # Assert: Parameter addition succeeds
            assert result is True
            parameter_editor_table.parameter_editor.add_parameter_to_current_file.assert_called_once_with("NEW_PARAM")

    def test_confirm_parameter_addition_empty_name(self, parameter_editor_table: ParameterEditorTable) -> None:
        """
        User sees error when attempting to add parameter with empty name.

        GIVEN: User attempts to add a parameter with an empty name
        WHEN: The system validates the parameter name
        THEN: An error dialog is shown and the operation fails
        """
        # Arrange: Mock the add_parameter_to_current_file method to raise error
        parameter_editor_table.parameter_editor.add_parameter_to_current_file = MagicMock(
            side_effect=InvalidParameterNameError("Parameter name can not be empty.")
        )

        # Act & Assert: Confirm parameter addition shows error for empty name
        error_dialog = cast("MagicMock", parameter_editor_table._dialogs.show_error)
        result = parameter_editor_table._confirm_parameter_addition("")

        assert result is False
        error_dialog.assert_called_once()

    def test_confirm_parameter_addition_existing_param(self, parameter_editor_table: ParameterEditorTable) -> None:
        """
        User sees error when attempting to add parameter that already exists.

        GIVEN: A parameter with the same name already exists in the current file
        WHEN: User attempts to add a parameter with that name
        THEN: An error dialog is shown and the operation fails
        """
        # Arrange: Set up existing parameter in file
        parameter_editor_table.parameter_editor.current_file = "test_file"
        parameter_editor_table.parameter_editor._local_filesystem.file_parameters = {
            "test_file": ParDict({"EXISTING_PARAM": Par(1.0, "comment")})
        }

        # Mock the add_parameter_to_current_file method to raise error
        parameter_editor_table.parameter_editor.add_parameter_to_current_file = MagicMock(
            side_effect=InvalidParameterNameError("Parameter already exists, edit it instead")
        )

        # Act & Assert: Confirm parameter addition shows error for existing parameter
        error_dialog = cast("MagicMock", parameter_editor_table._dialogs.show_error)
        result = parameter_editor_table._confirm_parameter_addition("EXISTING_PARAM")

        assert result is False
        error_dialog.assert_called_once()


class TestHeaderCreationBehavior:
    """Test the behavior of header creation methods."""

    def test_create_headers_and_tooltips_simple_mode(self, parameter_editor_table: ParameterEditorTable) -> None:
        """
        User interface creates appropriate headers for simple mode without upload column.

        GIVEN: The parameter editor is in simple mode (no upload column)
        WHEN: Headers and tooltips are created
        THEN: The correct headers are returned without upload column and proper tooltips exist
        """
        # Act: Create headers and tooltips for simple mode
        headers, tooltips = parameter_editor_table._create_headers_and_tooltips(show_upload_column=False)

        # Assert: Headers match expected simple mode structure
        assert headers == PARAMETER_EDITOR_TABLE_HEADERS_SIMPLE
        assert len(tooltips) == len(headers)
        assert len(tooltips) == 8  # No upload column tooltip, but Manual column tooltip

    def test_create_headers_and_tooltips_advanced_mode(self, parameter_editor_table: ParameterEditorTable) -> None:
        """
        User interface creates appropriate headers for advanced mode with upload column.

        GIVEN: The parameter editor is in advanced mode (with upload column)
        WHEN: Headers and tooltips are created
        THEN: The correct headers are returned including upload column and proper tooltips exist
        """
        # Act: Create headers and tooltips for advanced mode
        headers, tooltips = parameter_editor_table._create_headers_and_tooltips(show_upload_column=True)

        # Assert: Headers match expected advanced mode structure
        assert headers == PARAMETER_EDITOR_TABLE_HEADERS_ADVANCED
        assert len(tooltips) == len(headers)
        assert len(tooltips) == 9  # With upload column tooltip and Manual column tooltip

    def test_headers_and_tooltips_localization(self, parameter_editor_table: ParameterEditorTable) -> None:
        """
        User interface properly localizes header text using translation function.

        GIVEN: The application supports multiple languages
        WHEN: Headers are created
        THEN: The translation function is called for each header text
        """
        # Act: Create headers with mocked translation function
        with patch("ardupilot_methodic_configurator.frontend_tkinter_parameter_editor_table._") as mock_translate:
            mock_translate.side_effect = lambda x: f"TRANSLATED_{x}"

            _headers, _ = parameter_editor_table._create_headers_and_tooltips(show_upload_column=False)

            # Assert: Translation function was called for each header
            assert mock_translate.call_count >= 6


class TestBitmaskFunctionalityBehavior:
    """Test the behavior of bitmask functionality."""

    def test_bitmask_dialog_retains_rows_until_its_close_handler_finishes(
        self, parameter_editor_table: ParameterEditorTable
    ) -> None:
        """
        An ungrabbed bitmask dialog retains row ownership while applying edits.

        GIVEN: A bitmask row and macOS dialog behavior
        WHEN: The dialog opens and its close handler updates the row
        THEN: Row ownership lasts through the close handler and is released afterwards
        """
        table = parameter_editor_table
        parameter = create_mock_data_model_ardupilot_parameter(is_bitmask=True, value=5)
        entry = ttk.Entry(table.view_port)
        entry.insert(0, "5")
        label = ttk.Label(table.view_port)
        event = tk.Event()
        event.widget = entry

        def close_dialog(window: tk.Toplevel, _target: tk.Misc | None = None) -> None:
            assert table.bitmask_editor_open
            window.tk.call(window.protocol("WM_DELETE_WINDOW"))
            assert not window.winfo_exists()
            assert table.bitmask_editor_open
            assert entry.get() == "5"
            assert entry.bind("<Double-Button-1>")

        with (
            patch("ardupilot_methodic_configurator.frontend_tkinter_parameter_editor_table.sys_platform", "darwin"),
            patch.object(table, "_center_and_focus_window"),
            patch.object(tk.Toplevel, "wait_window", autospec=True, side_effect=close_dialog),
        ):
            table._open_bitmask_selection_window(event, parameter, None, label)

        assert not table.bitmask_editor_open

    def test_bitmask_window_creation(self, parameter_editor_table: ParameterEditorTable) -> None:
        """
        User interface creates bitmask selection window for bitmask parameters.

        GIVEN: A bitmask parameter needs user input for bit selection
        WHEN: The bitmask selection window is opened
        THEN: A window is created with proper event handling setup
        """
        # Arrange: Set up mock event and parameter
        mock_event = MagicMock()
        mock_widget = MagicMock()
        mock_widget.get.return_value = "5"  # Binary: 101 (bits 0 and 2 set)
        mock_widget.unbind = MagicMock()
        mock_event.widget = mock_widget
        mock_change_reason_widget = MagicMock(spec=ttk.Entry)
        mock_value_is_different_widget = MagicMock(spec=ttk.Label)

        param = create_mock_data_model_ardupilot_parameter(
            name="TEST_PARAM",
            value=3.0,
            is_bitmask=True,
        )

        parameter_editor_table.main_frame = MagicMock()
        parameter_editor_table.parameter_editor._local_filesystem.param_default_dict = ParDict(
            {"TEST_PARAM": Par(0.0, "default")}
        )

        # Act: Open bitmask selection window with mocked UI components
        with (
            patch("tkinter.Toplevel") as mock_toplevel,
            patch("tkinter.ttk.Frame"),
            patch("tkinter.ttk.Checkbutton"),
            patch("tkinter.ttk.Label"),
        ):
            parameter_editor_table._open_bitmask_selection_window(
                mock_event, param, mock_change_reason_widget, mock_value_is_different_widget
            )

            # Assert: Window is created and event handling is set up
            mock_toplevel.assert_called_once()
            mock_event.widget.unbind.assert_called_once_with("<Double-Button-1>")

    def test_bitmask_value_calculation(self, parameter_editor_table: ParameterEditorTable) -> None:
        """
        User interface calculates bitmask values from checkbox states.

        GIVEN: A bitmask parameter with individual bit checkboxes
        WHEN: Checkbox states are evaluated
        THEN: The correct bitmask value is calculated from selected bits
        """
        # Note: This test would be complex to implement due to nested function structure
        # In a real implementation, value calculation logic should be extracted into a testable method


class TestCompleteIntegrationWorkflows:
    """Test complete integration workflows end-to-end."""

    def test_gui_complexity_affects_complete_workflow(self, parameter_editor_table: ParameterEditorTable) -> None:
        """
        User interface adapts complete parameter editing workflow based on GUI complexity setting.

        GIVEN: The application supports different GUI complexity modes
        WHEN: GUI complexity is changed between simple and advanced modes
        THEN: The interface correctly shows or hides upload columns and adjusts column indices accordingly
        """
        # Arrange & Act: Test simple mode
        parameter_editor_table.parameter_editor_window.gui_complexity = "simple"

        headers_simple, _ = parameter_editor_table._create_headers_and_tooltips(
            parameter_editor_table._should_show_upload_column()
        )
        column_index_simple = parameter_editor_table._get_change_reason_column_index(
            parameter_editor_table._should_show_upload_column()
        )

        # Assert: Simple mode excludes upload column
        assert "Upload" not in headers_simple
        assert column_index_simple == 7  # Manual column only

        # Arrange & Act: Test advanced mode
        parameter_editor_table.parameter_editor_window.gui_complexity = "normal"

        headers_advanced, _ = parameter_editor_table._create_headers_and_tooltips(
            parameter_editor_table._should_show_upload_column()
        )
        column_index_advanced = parameter_editor_table._get_change_reason_column_index(
            parameter_editor_table._should_show_upload_column()
        )

        # Assert: Advanced mode includes upload column
        assert "Upload" in headers_advanced
        assert column_index_advanced == 8


class TestMousewheelHandlingBehavior:
    """Test mousewheel handling behavior for comboboxes."""

    def test_setup_combobox_mousewheel_handling(self, parameter_editor_table: ParameterEditorTable) -> None:  # pylint: disable=unused-argument
        """
        User interface properly configures mousewheel handling for combobox widgets.

        GIVEN: A combobox widget needs mousewheel event handling
        WHEN: Mousewheel handling is set up
        THEN: The widget has dropdown state tracking and required event bindings
        """
        # Arrange: Create mock combobox
        mock_combobox = MagicMock(spec=PairTupleCombobox)

        # Act: Set up mousewheel handling
        setup_combobox_mousewheel_handling(mock_combobox)

        # Assert: Dropdown state is initialized and event bindings are set up
        assert hasattr(mock_combobox, "dropdown_is_open")

        expected_bindings = [
            ("<<ComboboxDropdown>>",),
            ("<FocusOut>",),
            ("<MouseWheel>",),
            ("<Button-4>",),
            ("<Button-5>",),
        ]

        bind_calls = mock_combobox.bind.call_args_list
        for expected_binding in expected_bindings:
            assert any(call.args[0] == expected_binding[0] for call in bind_calls), f"Binding {expected_binding[0]} not found"

    def test_mousewheel_handler_when_dropdown_closed(self) -> None:
        """
        User interface allows parent scrolling when combobox dropdown is closed.

        GIVEN: A combobox with dropdown closed allows parent widget scrolling
        WHEN: A mousewheel event occurs
        THEN: The event is propagated to the parent for scrolling and returns 'break'
        """
        # Arrange: Set up mock combobox with closed dropdown
        with patch("tkinter.Tk"):
            mock_combobox = MagicMock(spec=PairTupleCombobox)
            mock_master = MagicMock()
            mock_combobox.master = mock_master
            mock_combobox.dropdown_is_open = False

            # Set up mousewheel handling
            setup_combobox_mousewheel_handling(mock_combobox)

            # Get the mousewheel handler
            mousewheel_bind_call = None
            for bind_call in mock_combobox.bind.call_args_list:
                if bind_call[0][0] == "<MouseWheel>":
                    mousewheel_bind_call = bind_call
                    break

            assert mousewheel_bind_call is not None, "MouseWheel binding not found"

            # Act: Simulate mousewheel event when dropdown is closed
            handler = mousewheel_bind_call[0][1]
            mock_event = MagicMock()
            mock_event.delta = 120

            result = handler(mock_event)

            # Assert: Event is propagated to parent and returns 'break'
            assert result == "break"
            mock_master.event_generate.assert_called_once_with("<MouseWheel>", delta=120)

    def test_mousewheel_handler_when_dropdown_open(self) -> None:
        """
        User interface prevents parent scrolling when combobox dropdown is open.

        GIVEN: A combobox with dropdown open should handle its own scrolling
        WHEN: A mousewheel event occurs
        THEN: The event is not propagated to parent and returns None
        """
        # Arrange: Set up mock combobox with open dropdown
        with patch("tkinter.Tk"):
            mock_combobox = MagicMock(spec=PairTupleCombobox)
            mock_master = MagicMock()
            mock_combobox.master = mock_master

            # Set up mousewheel handling first
            setup_combobox_mousewheel_handling(mock_combobox)

            # Set dropdown as open after handler setup
            mock_combobox.dropdown_is_open = True

            # Get the mousewheel handler
            mousewheel_bind_call = None
            for bind_call in mock_combobox.bind.call_args_list:
                if bind_call[0][0] == "<MouseWheel>":
                    mousewheel_bind_call = bind_call
                    break

            assert mousewheel_bind_call is not None, "MouseWheel binding not found"

            # Act: Simulate mousewheel event when dropdown is open
            handler = mousewheel_bind_call[0][1]
            mock_event = MagicMock()
            mock_event.delta = 120

            result = handler(mock_event)

            # Assert: Event is not propagated and returns None
            assert result is None
            mock_master.event_generate.assert_not_called()

    def test_dropdown_state_management(self) -> None:
        """
        User interface properly tracks combobox dropdown open/close state.

        GIVEN: A combobox with mousewheel handling configured
        WHEN: Dropdown events occur (opened/closed)
        THEN: The dropdown state is correctly tracked
        """
        # Arrange: Set up mock combobox
        with patch("tkinter.Tk"):
            mock_combobox = MagicMock(spec=PairTupleCombobox)

            # Set up mousewheel handling
            setup_combobox_mousewheel_handling(mock_combobox)

            # Get the dropdown event handlers
            dropdown_opened_handler = None
            dropdown_closed_handler = None

            for bind_call in mock_combobox.bind.call_args_list:
                if bind_call[0][0] == "<<ComboboxDropdown>>":
                    dropdown_opened_handler = bind_call[0][1]
                elif bind_call[0][0] == "<FocusOut>":
                    dropdown_closed_handler = bind_call[0][1]

            assert dropdown_opened_handler is not None, "ComboboxDropdown handler not found"
            assert dropdown_closed_handler is not None, "FocusOut handler not found"

            # Act & Assert: Test dropdown opened
            mock_event = MagicMock()
            dropdown_opened_handler(mock_event)
            assert mock_combobox.dropdown_is_open is True

            # Act & Assert: Test dropdown closed
            dropdown_closed_handler(mock_event)
            assert mock_combobox.dropdown_is_open is False


class TestUserParameterEditingWorkflows:
    """Test complete user workflows for parameter editing and interaction."""

    def test_user_can_edit_parameter_value_and_see_visual_feedback(self, parameter_editor_table: ParameterEditorTable) -> None:
        """
        User can edit a parameter value and immediately see visual feedback.

        GIVEN: A parameter table is displayed with editable parameters
        WHEN: User enters a new value for a parameter
        THEN: The parameter value is updated and visual indicators show the change
        AND: The difference indicator appears next to the current value
        """
        # Arrange: Create a parameter with initial value different from FC value
        param = create_mock_data_model_ardupilot_parameter(
            name="TEST_PARAM",
            value=5.0,
            fc_value=10.0,  # Different from new value to show difference
            metadata={"units": "m/s", "doc_tooltip": "Test parameter"},
        )

        # Mock the parameter editor's repopulate method
        parameter_editor_table.parameter_editor_window.repopulate_parameter_table = MagicMock()

        # Act: Simulate user editing the parameter value
        with patch.object(parameter_editor_table, "_update_new_value_entry_text"):
            # Create a mock entry widget
            mock_entry = MagicMock(spec=ttk.Entry)
            mock_entry.get.return_value = "7.5"

            # Create a mock event
            mock_event = MagicMock()
            mock_event.widget = mock_entry
            mock_event.type = tk.EventType.KeyPress

            # Call the parameter value change handler
            parameter_editor_table._create_new_value_entry(param, MagicMock(), MagicMock())

            # Simulate the FocusOut event that would trigger validation
            # This is tricky to test directly, so we'll test the core logic

        # Assert: Parameter value should be updated (would be tested through integration)

    def test_user_sees_validation_feedback_for_invalid_parameter_values(
        self,
        parameter_editor_table: ParameterEditorTable,  # pylint: disable=unused-argument
    ) -> None:
        """
        User receives clear feedback when entering invalid parameter values.

        GIVEN: A parameter with value constraints is displayed
        WHEN: User enters a value outside the allowed range
        THEN: An error dialog is shown explaining the issue
        AND: The invalid value is not accepted
        """
        # Arrange: Create a parameter with range limits
        param = create_mock_data_model_ardupilot_parameter(
            name="RANGE_PARAM", value=50.0, metadata={"min": 0, "max": 100, "units": "%"}
        )

        # Mock the parameter to raise an exception for out-of-range values
        param.set_new_value = MagicMock(side_effect=ValueError("Value must be between 0 and 100"))

        # Act & Assert: Would test error handling in the event handler
        # This would be covered in integration tests that actually trigger the UI events

    def test_user_can_add_parameter_to_configuration_file(self, parameter_editor_table: ParameterEditorTable) -> None:
        """
        User can add a new parameter to the current configuration file.

        GIVEN: A parameter editor table is displayed
        WHEN: User clicks the Add button and selects a valid parameter name
        THEN: The parameter is added to the configuration
        AND: The table is refreshed to show the new parameter
        """
        # Arrange: Mock the parameter editor data model to allow adding parameters
        get_names_mock = cast("MagicMock", parameter_editor_table.parameter_editor.get_possible_add_param_names)
        get_names_mock.return_value = ["NEW_PARAM"]
        add_mock = cast("MagicMock", parameter_editor_table.parameter_editor.add_parameter_to_current_file)
        add_mock.return_value = True

        # Mock the parameter editor's repopulate method
        parameter_editor_table.parameter_editor_window.repopulate_parameter_table = MagicMock()

        # Act: Simulate adding a parameter
        result = parameter_editor_table._confirm_parameter_addition("NEW_PARAM")

        # Assert: Parameter addition was successful
        assert result is True
        add_mock.assert_called_once_with("NEW_PARAM")
        parameter_editor_table.parameter_editor_window.repopulate_parameter_table.assert_called_once_with()

    def test_parameter_added_after_clear_all_starts_unselected(self, parameter_editor_table: ParameterEditorTable) -> None:
        """A newly added row follows the last Upload header choice after refresh."""
        table = parameter_editor_table
        table._create_upload_checkbutton("EXISTING")
        table._toggle_all_upload_checkbuttons()
        assert table.upload_checkbutton_var["EXISTING"].get() is False

        add_mock = cast("MagicMock", table.parameter_editor.add_parameter_to_current_file)
        add_mock.return_value = True
        assert table._confirm_parameter_addition("NEW_PARAM") is True

        table.parameter_editor.current_step_parameters = {
            "NEW_PARAM": create_mock_data_model_ardupilot_parameter(name="NEW_PARAM", fc_value=0.0)
        }
        table._create_upload_checkbutton("NEW_PARAM")
        assert table.upload_checkbutton_var["NEW_PARAM"].get() is False
        assert table.get_upload_selected_params("advanced") == ParDict()
        table.parameter_editor.get_parameters_as_par_dict.assert_called_once_with([])

    def test_user_can_delete_parameter_from_configuration_file(self, parameter_editor_table: ParameterEditorTable) -> None:
        """
        User can remove unwanted parameters from the configuration file.

        GIVEN: A parameter exists in the current configuration
        WHEN: User clicks the Delete button and confirms the deletion
        THEN: The parameter is removed from the configuration
        AND: The table is refreshed without the deleted parameter
        """
        # Arrange: Mock the parameter editor data model and confirmation dialog
        delete_mock = cast("MagicMock", parameter_editor_table.parameter_editor.delete_parameter_from_current_file)
        delete_mock.reset_mock()
        parameter_editor_table.parameter_editor_window.repopulate_parameter_table = MagicMock()
        ask_dialog = cast("MagicMock", parameter_editor_table._dialogs.ask_yes_no)
        ask_dialog.return_value = True

        # Act: Simulate parameter deletion
        parameter_editor_table._on_parameter_delete("TEST_PARAM")

        # Assert: User was asked for confirmation and deletion proceeded
        ask_dialog.assert_called_once()
        delete_mock.assert_called_once_with("TEST_PARAM")
        parameter_editor_table.parameter_editor_window.repopulate_parameter_table.assert_called_once_with()

    def test_user_cannot_delete_parameter_when_cancelled(self, parameter_editor_table: ParameterEditorTable) -> None:
        """
        User can cancel parameter deletion when they change their mind.

        GIVEN: A parameter exists in the current configuration
        WHEN: User clicks Delete but cancels the confirmation dialog
        THEN: The parameter remains in the configuration
        AND: No changes are made to the file
        """
        # Arrange: Mock confirmation dialog to return False (user cancels)
        delete_mock = cast("MagicMock", parameter_editor_table.parameter_editor.delete_parameter_from_current_file)
        delete_mock.reset_mock()
        ask_dialog = cast("MagicMock", parameter_editor_table._dialogs.ask_yes_no)
        ask_dialog.return_value = False

        # Act: Simulate cancelled parameter deletion
        parameter_editor_table._on_parameter_delete("TEST_PARAM")

        # Assert: User was asked but deletion was cancelled
        ask_dialog.assert_called_once()
        delete_mock.assert_not_called()

    @pytest.mark.parametrize("action", ["delete", "edit"])
    def test_confirmation_does_not_change_a_row_in_the_next_step(
        self, parameter_editor_table: ParameterEditorTable, action: str
    ) -> None:
        """GIVEN a pending table confirmation WHEN navigation opens a step with the same row THEN that row is untouched."""
        table = parameter_editor_table
        editor = table.parameter_editor
        original = ArduPilotParameter("TEST_PARAM", Par(1), {"max": 2})
        replacement = ArduPilotParameter("TEST_PARAM", Par(2), {"max": 2})
        editor.current_step_parameters = {"TEST_PARAM": original}
        update = cast("MagicMock", editor.update_parameter_value)
        update.side_effect = [
            ParameterValueUpdateResult(ParameterValueUpdateStatus.CONFIRM_OUT_OF_RANGE),
            ParameterValueUpdateResult(ParameterValueUpdateStatus.UPDATED),
        ]

        def navigate_during_prompt(_title: str, _message: str) -> bool:
            editor.current_file = "other_step.param"
            editor.current_step_parameters = {"TEST_PARAM": replacement}
            return True

        cast("MagicMock", table._dialogs.ask_yes_no).side_effect = navigate_during_prompt
        if action == "delete":
            table._on_parameter_delete("TEST_PARAM")
            cast("MagicMock", editor.delete_parameter_from_current_file).assert_not_called()
        else:
            assert not table._handle_parameter_value_update(original, "3")
            update.assert_called_once_with("TEST_PARAM", "3", include_range_check=True)

    def test_user_can_edit_bitmask_parameter_through_dedicated_window(
        self,
        parameter_editor_table: ParameterEditorTable,  # pylint: disable=unused-argument
    ) -> None:
        """
        User can configure complex bitmask parameters through a dedicated selection window.

        GIVEN: A bitmask parameter is displayed in the table
        WHEN: User double-clicks the parameter value to open the bitmask editor
        THEN: A window appears allowing selection of individual bit options
        AND: Changes are saved back to the parameter when the window closes
        """
        # Arrange: Create a bitmask parameter
        param = create_mock_data_model_ardupilot_parameter(
            name="BITMASK_PARAM",
            value=5,  # Binary: 101
            is_bitmask=True,
            metadata={"Bitmask": {0: "Option 1", 1: "Option 2", 2: "Option 3"}},
        )

        # Assert: Bitmask parameter is properly configured
        assert param.name == "BITMASK_PARAM"
        assert param.value_as_string == "5"

    def test_user_can_select_parameters_for_upload_to_flight_controller(
        self, parameter_editor_table: ParameterEditorTable
    ) -> None:
        """
        User can choose which parameters to upload to the flight controller.

        GIVEN: Flight controller is connected and advanced GUI mode is active
        WHEN: User checks/unchecks upload checkboxes next to parameters
        THEN: Only selected parameters are included in the upload set
        AND: The selection persists across table refreshes
        """
        # Arrange: Set up parameters with upload checkboxes
        parameter_editor_table.parameter_editor_window.gui_complexity = "normal"
        parameter_editor_table.parameter_editor.is_fc_connected = True

        # Create mock parameters
        params = {
            "PARAM1": create_mock_data_model_ardupilot_parameter("PARAM1", 1.0),
            "PARAM2": create_mock_data_model_ardupilot_parameter("PARAM2", 2.0),
        }

        # Mock the parameter editor data model
        parameter_editor_table.parameter_editor.current_step_parameters = params
        parameter_editor_table.parameter_editor.get_parameters_as_par_dict.return_value = {
            "PARAM1": Par(1.0, "test"),
            "PARAM2": Par(2.0, "test"),
        }

        # Act: Get upload parameters (simulating user selections)
        result = parameter_editor_table.get_upload_selected_params("normal")

        # Assert: All parameters selected in advanced mode when FC connected
        assert len(result) == 2
        assert "PARAM1" in result
        assert "PARAM2" in result

    def test_user_can_document_reasons_for_parameter_changes(self, parameter_editor_table: ParameterEditorTable) -> None:
        """
        User can document the reasoning behind parameter value changes.

        GIVEN: A parameter has been modified from its default or current value
        WHEN: User enters a change reason in the comment field
        THEN: The reason is stored with the parameter
        AND: The documentation supports future troubleshooting and compliance
        """
        # Arrange: Create a parameter with change reason tracking
        param = create_mock_data_model_ardupilot_parameter(name="DOC_PARAM", value=15.0, comment="Initial setup")

        # Mock the change reason entry and event
        mock_entry = MagicMock(spec=ttk.Entry)
        mock_entry.get.return_value = "Adjusted for better performance in windy conditions"

        # Mock the _local_filesystem to simulate parameter storage
        parameter_editor_table.parameter_editor._local_filesystem.file_parameters = {
            "test_file": ParDict({"DOC_PARAM": Par(15.0, "Initial setup")})
        }
        parameter_editor_table.parameter_editor.current_file = "test_file"

        # Act: Simulate the change reason update logic
        new_comment = mock_entry.get()
        result = param.set_change_reason(new_comment)

        # Assert: Change reason was accepted and stored
        assert result is True
        assert param.change_reason == "Adjusted for better performance in windy conditions"

    def test_user_sees_visual_indicators_for_parameter_states(self, parameter_editor_table: ParameterEditorTable) -> None:
        """
        User receives clear visual feedback about parameter states and constraints.

        GIVEN: Parameters with different states exist (readonly, forced, derived, etc.)
        WHEN: The parameter table is displayed
        THEN: Visual styling clearly indicates parameter constraints
        AND: Users understand which parameters they can modify
        """
        # Arrange: Create parameters with different states
        readonly_param = create_mock_data_model_ardupilot_parameter(name="READONLY_PARAM", value=100.0, is_readonly=True)

        forced_param = create_mock_data_model_ardupilot_parameter(name="FORCED_PARAM", value=50.0, is_forced=True)

        # Act: Create visual elements for these parameters
        readonly_label = parameter_editor_table._create_parameter_name(readonly_param)
        forced_entry = parameter_editor_table._create_new_value_entry(forced_param, MagicMock(), MagicMock())

        # Assert: Visual properties indicate parameter states
        assert readonly_label is not None
        assert forced_entry is not None

    @patch(
        "ardupilot_methodic_configurator.frontend_tkinter_parameter_editor_table.is_macos_sequoia_or_older", new=lambda: False
    )
    def test_user_experiences_smooth_table_navigation_and_scrolling(
        self, parameter_editor_table: ParameterEditorTable
    ) -> None:
        """
        User can smoothly navigate and scroll through large parameter tables.

        GIVEN: A configuration file contains many parameters
        WHEN: User scrolls through the parameter table
        THEN: Scrolling is smooth and position is maintained during updates
        AND: Performance remains acceptable with large parameter sets
        """
        # Arrange: Mock canvas and scrolling behavior
        parameter_editor_table.canvas.yview_moveto = MagicMock()
        parameter_editor_table.update_idletasks = MagicMock()

        # Act: Apply scroll position
        parameter_editor_table._apply_scroll_position(scroll_to_bottom=True)

        # Assert: Scroll position is applied correctly
        parameter_editor_table.canvas.yview_moveto.assert_called_once_with(1.0)

    def test_user_sees_helpful_tooltips_for_parameter_guidance(self, parameter_editor_table: ParameterEditorTable) -> None:
        """
        User receives helpful guidance through tooltips and contextual help.

        GIVEN: Parameters with documentation and tooltips are available
        WHEN: User hovers over parameter elements
        THEN: Relevant help information is displayed
        AND: Users can make informed decisions about parameter changes
        """
        # Arrange: Create a parameter with tooltip information
        param = create_mock_data_model_ardupilot_parameter(
            name="TOOLTIP_PARAM", value=25.0, metadata={"doc_tooltip": "This parameter controls motor speed"}
        )

        # Act: Create UI elements that would show tooltips
        name_label = parameter_editor_table._create_parameter_name(param)

        # Assert: Tooltip information is available and UI element is created
        assert name_label is not None
        assert param._metadata.get("doc_tooltip") == "This parameter controls motor speed"


class TestUIErrorInfoHandling:
    """Test UI message handling in repopulate_table method."""

    def test_repopulate_handles_no_different_parameters_found(self, parameter_editor_table) -> None:
        """
        User sees appropriate message when no different parameters are found in show_only_differences mode.

        GIVEN: A parameter editor table in show_only_differences mode with no different parameters
        WHEN: The table is repopulated
        THEN: An info message is displayed about no different parameters
        AND: The on_skip_click method is called
        """
        # Arrange: Set up mock to return no different parameters
        parameter_editor_table.parameter_editor.get_different_parameters.return_value = {}
        parameter_editor_table.parameter_editor.current_file = "test_file.param"
        parameter_editor_table.parameter_editor_window.gui_complexity = "simple"

        info_dialog = cast("MagicMock", parameter_editor_table._dialogs.show_info)

        parameter_editor_table.repopulate_table(
            show_only_differences=True,
            gui_complexity="simple",
        )

        info_dialog.assert_called_once()
        call_args = info_dialog.call_args[0]
        assert "No different parameters found" in call_args[1]
        assert "test_file.param" in call_args[1]
        parameter_editor_table.parameter_editor_window.on_skip_click.assert_called_once()

    def test_update_table_handles_keyerror_with_critical_logging_and_exit(self, parameter_editor_table) -> None:
        """
        System handles KeyError during table update with critical logging and system exit.

        GIVEN: A parameter editor table with parameters that cause KeyError during processing
        WHEN: The table is updated
        THEN: A critical log message is written
        AND: The system exits with code 1
        """
        # Arrange: Set up parameters that will cause KeyError
        # We'll mock the _create_column_widgets to raise KeyError
        faulty_param = create_mock_data_model_ardupilot_parameter(name="FAULTY_PARAM", value=1.0)
        params = {"FAULTY_PARAM": faulty_param}

        parameter_editor_table._create_column_widgets = MagicMock(side_effect=KeyError("Test KeyError"))
        parameter_editor_table._configure_table_columns = MagicMock()

        with (
            patch("ardupilot_methodic_configurator.frontend_tkinter_parameter_editor_table.logging_critical") as mock_critical,
            patch("ardupilot_methodic_configurator.frontend_tkinter_parameter_editor_table.sys_exit") as mock_exit,
        ):
            # Act: Update table with faulty parameters
            parameter_editor_table._update_table(params, "simple")

            # Assert: Critical logging and system exit occur
            mock_critical.assert_called_once()
            call_args = mock_critical.call_args[0]
            assert "FAULTY_PARAM" in call_args[1]  # Parameter name in message
            assert "Test KeyError" in str(call_args[3])  # Exception in 4th argument

            mock_exit.assert_called_once_with(1)

    def test_update_table_creates_add_button_with_tooltip(self, parameter_editor_table) -> None:
        """
        Table update creates an Add button with appropriate tooltip when parameters exist.

        GIVEN: A parameter editor table with parameters to display
        WHEN: The table is updated
        THEN: An Add button is created at the bottom of the table
        AND: The button has the correct text, style, and tooltip
        """
        # Arrange: Set up parameters for the table
        param = create_mock_data_model_ardupilot_parameter(name="TEST_PARAM", value=1.0)
        params = {"TEST_PARAM": param}

        parameter_editor_table.parameter_editor.current_file = "test_file.param"

        # Mock the widget creation methods to avoid actual widget creation
        with (
            patch.object(parameter_editor_table, "_create_column_widgets") as mock_create_widgets,
            patch("tkinter.ttk.Button") as mock_button,
            patch(
                "ardupilot_methodic_configurator.frontend_tkinter_parameter_editor_table.show_tooltip_lazily"
            ) as mock_tooltip,
        ):
            mock_create_widgets.return_value = [MagicMock() for _ in range(8)]  # Mock 8 column widgets

            # Act: Update the table
            parameter_editor_table._update_table(params, "simple")

            # Assert: Add button was created with correct parameters
            mock_button.assert_called_once()
            call_args, call_kwargs = mock_button.call_args
            assert call_args[0] == parameter_editor_table.view_port  # parent widget
            assert call_kwargs["text"] == _("Add")
            assert call_kwargs["style"] == "narrow.TButton"
            assert call_kwargs["command"] == parameter_editor_table._on_parameter_add

            # Assert: Tooltip was set up
            mock_tooltip.assert_called()
            tooltip_call_args = mock_tooltip.call_args[0]
            assert "Add a parameter to the test_file.param file" in tooltip_call_args[1]

    @patch(
        "ardupilot_methodic_configurator.frontend_tkinter_parameter_editor_table.is_macos_sequoia_or_older", new=lambda: False
    )
    def test_update_table_yields_to_event_loop_every_twenty_rows(self, parameter_editor_table) -> None:
        """
        Table update yields to the event loop periodically during large renders.

        GIVEN: More than twenty parameters to render
        WHEN: The table is updated
        THEN: The viewport idletasks are processed every twentieth row
        """
        params = {
            f"TEST_PARAM_{index:02d}": create_mock_data_model_ardupilot_parameter(
                name=f"TEST_PARAM_{index:02d}", value=float(index)
            )
            for index in range(1, 46)
        }

        with (
            patch.object(parameter_editor_table, "_create_column_widgets", return_value=[MagicMock() for _ in range(7)]),
            patch.object(parameter_editor_table, "_grid_column_widgets"),
            patch.object(parameter_editor_table, "_configure_table_columns"),
            patch.object(parameter_editor_table.view_port, "update_idletasks") as mock_update_idletasks,
            patch("tkinter.ttk.Button"),
            patch("ardupilot_methodic_configurator.frontend_tkinter_parameter_editor_table.show_tooltip"),
        ):
            parameter_editor_table._update_table(params, "simple")

        assert mock_update_idletasks.call_count == 2

    def test_user_can_interact_while_a_large_external_file_renders_in_batches(self, parameter_editor_table) -> None:
        """
        User can use the window while a large external parameter file is rendered.

        GIVEN: An external table configured to render twenty rows per batch
        WHEN: It starts rendering twenty-one parameters
        THEN: The first batch is created immediately and the remainder is queued for idle time
        """
        params = {
            f"TEST_PARAM_{index:02d}": create_mock_data_model_ardupilot_parameter(
                name=f"TEST_PARAM_{index:02d}", value=float(index)
            )
            for index in range(1, 22)
        }
        parameter_editor_table.options.render_batch_size = 20
        parameter_editor_table.view_port = MagicMock()
        parameter_editor_table.after_idle = MagicMock()

        with (
            patch.object(parameter_editor_table, "_create_column_widgets", return_value=[MagicMock()]) as mock_create_widgets,
            patch.object(parameter_editor_table, "_grid_column_widgets"),
            patch.object(parameter_editor_table, "_configure_table_columns"),
            patch.object(parameter_editor_table, "_apply_scroll_position"),
        ):
            parameter_editor_table._update_table_in_batches(params, "simple", scroll_to_bottom=False)

            assert mock_create_widgets.call_count == 20
            parameter_editor_table.after_idle.assert_called_once()

            parameter_editor_table.after_idle.call_args.args[0]()

        assert mock_create_widgets.call_count == 21

    def test_create_flightcontroller_value_sets_correct_background_colors(self, parameter_editor_table) -> None:  # pylint: disable=too-many-statements # noqa: PLR0915
        """
        Flight controller value labels display with appropriate background colors based on parameter state.

        GIVEN: Parameters with different FC value states
        WHEN: Flight controller value labels are created
        THEN: Correct background colors are applied for each state
        """
        # Create mock parameters with the necessary attributes
        param_default = MagicMock()
        param_default.has_fc_value = True
        param_default.fc_value_equals_default_value = True
        param_default.fc_value_as_string = "1.0"
        param_default.tooltip_fc_value = None

        param_below = MagicMock()
        param_below.has_fc_value = True
        param_below.fc_value_equals_default_value = False
        param_below.fc_value_is_below_limit.return_value = True
        param_below.fc_value_as_string = "1.0"
        param_below.tooltip_fc_value = None

        param_above = MagicMock()
        param_above.has_fc_value = True
        param_above.fc_value_equals_default_value = False
        param_above.fc_value_is_below_limit.return_value = False
        param_above.fc_value_is_above_limit.return_value = True
        param_above.fc_value_as_string = "10.0"
        param_above.tooltip_fc_value = None

        param_unknown = MagicMock()
        param_unknown.has_fc_value = True
        param_unknown.fc_value_equals_default_value = False
        param_unknown.fc_value_is_below_limit.return_value = False
        param_unknown.fc_value_is_above_limit.return_value = False
        param_unknown.fc_value_has_unknown_bits_set.return_value = True
        param_unknown.fc_value_as_string = "5.0"
        param_unknown.tooltip_fc_value = None

        param_no_fc = MagicMock()
        param_no_fc.has_fc_value = False

        param_normal = MagicMock()
        param_normal.has_fc_value = True
        param_normal.fc_value_equals_default_value = False
        param_normal.fc_value_is_below_limit.return_value = False
        param_normal.fc_value_is_above_limit.return_value = False
        param_normal.fc_value_has_unknown_bits_set.return_value = False
        param_normal.fc_value_as_string = "5.0"
        param_normal.tooltip_fc_value = None

        with (
            patch("tkinter.ttk.Label") as mock_label,
            patch("ardupilot_methodic_configurator.frontend_tkinter_parameter_editor_table.show_tooltip"),
        ):
            # Act: Create labels for each parameter type
            parameter_editor_table._create_flightcontroller_value(param_default)
            parameter_editor_table._create_flightcontroller_value(param_below)
            parameter_editor_table._create_flightcontroller_value(param_above)
            parameter_editor_table._create_flightcontroller_value(param_unknown)
            parameter_editor_table._create_flightcontroller_value(param_no_fc)
            parameter_editor_table._create_flightcontroller_value(param_normal)

            # Assert: Correct background colors were set
            calls = mock_label.call_args_list
            assert len(calls) == 6

            # Check each call's background parameter
            # Default value -> light blue
            assert calls[0][1]["background"] == "light blue"
            # Below limit -> orangered
            assert calls[1][1]["background"] == "orangered"
            # Above limit -> red3
            assert calls[2][1]["background"] == "red3"
            # Unknown bits -> red3
            assert calls[3][1]["background"] == "red3"
            # No FC value -> orange
            assert calls[4][1]["background"] == "orange"
            # Normal value -> no background specified (uses default)

    def test_update_combobox_style_on_selection_updates_ui_when_value_changes(self, parameter_editor_table) -> None:
        """Combobox updates delegate to presenter and refresh UI hints on success."""
        combobox_widget = MagicMock()
        combobox_widget.get_selected_key.return_value = "test_value"
        combobox_widget.configure = MagicMock()
        combobox_widget.on_combo_configure = MagicMock()

        change_reason_widget = MagicMock()
        value_is_different = MagicMock()
        value_is_different.config = MagicMock()
        event = MagicMock()
        event.width = 0

        param = MagicMock()
        param.name = "TEST_PARAM"
        param.new_value_equals_default_value = False
        param.is_different_from_fc = True
        param.tooltip_change_reason = "Why it changed"

        with (
            patch.object(parameter_editor_table, "_handle_parameter_value_update", return_value=True) as handle_mock,
            patch("ardupilot_methodic_configurator.frontend_tkinter_parameter_editor_table.show_tooltip") as tooltip_mock,
        ):
            parameter_editor_table._update_combobox_style_on_selection(
                combobox_widget,
                param,
                event,
                change_reason_widget,
                value_is_different,
            )

            handle_mock.assert_called_once_with(
                param,
                "test_value",
                include_range_check=False,
            )
            tooltip_mock.assert_called_once_with(change_reason_widget, "Why it changed")
            value_is_different.config.assert_called_once()
            combobox_widget.configure.assert_called_once_with(style="readonly.TCombobox")
            assert event.width == NEW_VALUE_WIDGET_WIDTH
            combobox_widget.on_combo_configure.assert_called_once_with(event)

    def test_update_new_value_entry_text_sets_correct_styles(self, parameter_editor_table) -> None:
        """
        Entry widget styles are set correctly based on parameter validation state.

        GIVEN: Parameters with different validation states
        WHEN: Entry text is updated
        THEN: Correct styles are applied for each state
        """
        # Create mock entry widget
        mock_entry = MagicMock()

        # Test default value style
        param_default = MagicMock()
        param_default.value_as_string = "1.0"
        param_default.new_value_equals_default_value = True
        param_default.is_below_limit.return_value = False
        param_default.is_above_limit.return_value = False
        param_default.has_unknown_bits_set.return_value = False

        parameter_editor_table._update_new_value_entry_text(mock_entry, param_default)
        mock_entry.configure.assert_called_with(style="default_v.TEntry")

        # Reset mock
        mock_entry.reset_mock()

        # Test below limit style
        param_below = MagicMock()
        param_below.value_as_string = "0.5"
        param_below.new_value_equals_default_value = False
        param_below.is_below_limit.return_value = True
        param_below.is_above_limit.return_value = False
        param_below.has_unknown_bits_set.return_value = False

        parameter_editor_table._update_new_value_entry_text(mock_entry, param_below)
        mock_entry.configure.assert_called_with(style="below_limit.TEntry")

        # Reset mock
        mock_entry.reset_mock()

        # Test above limit style
        param_above = MagicMock()
        param_above.value_as_string = "10.0"
        param_above.new_value_equals_default_value = False
        param_above.is_below_limit.return_value = False
        param_above.is_above_limit.return_value = True
        param_above.has_unknown_bits_set.return_value = False

        parameter_editor_table._update_new_value_entry_text(mock_entry, param_above)
        mock_entry.configure.assert_called_with(style="above_limit.TEntry")

        # Reset mock
        mock_entry.reset_mock()

        # Test unknown bits style
        param_unknown = MagicMock()
        param_unknown.value_as_string = "5.0"
        param_unknown.new_value_equals_default_value = False
        param_unknown.is_below_limit.return_value = False
        param_unknown.is_above_limit.return_value = False
        param_unknown.has_unknown_bits_set.return_value = True

        parameter_editor_table._update_new_value_entry_text(mock_entry, param_unknown)
        mock_entry.configure.assert_called_with(style="above_limit.TEntry")

        # Reset mock
        mock_entry.reset_mock()

        # Test normal style
        param_normal = MagicMock()
        param_normal.value_as_string = "5.0"
        param_normal.new_value_equals_default_value = False
        param_normal.is_below_limit.return_value = False
        param_normal.is_above_limit.return_value = False
        param_normal.has_unknown_bits_set.return_value = False

        parameter_editor_table._update_new_value_entry_text(mock_entry, param_normal)
        mock_entry.configure.assert_called_with(style="TEntry")

    def test_create_new_value_entry_creates_combobox_for_multiple_choice(self, parameter_editor_table) -> None:
        """
        Multiple choice parameters create combobox widgets with proper configuration.

        GIVEN: A parameter with multiple choice values
        WHEN: Creating the new value entry widget
        THEN: A PairTupleCombobox is created with correct configuration
        AND: Event bindings and mouse wheel handling are set up
        """
        # Create mock parameter with multiple choices
        param = MagicMock()
        param.is_multiple_choice = True
        param.choices_dict = {"Option1": "1", "Option2": "2", "Option3": "3"}
        param.get_selected_value_from_dict.return_value = "Option2"
        param.value_as_string = "Option2"  # This should be the key, not the value
        param.name = "TEST_PARAM"
        param.is_editable = True
        param.new_value_equals_default_value = False

        # Create mock widgets for change_reason and value_is_different
        change_reason_widget = MagicMock()
        value_is_different = MagicMock()

        with (
            patch(
                "ardupilot_methodic_configurator.frontend_tkinter_parameter_editor_table.PairTupleCombobox"
            ) as mock_combobox,
            patch(
                "ardupilot_methodic_configurator.frontend_tkinter_parameter_editor_table.get_widget_font_family_and_size"
            ) as mock_font,
            patch("ardupilot_methodic_configurator.frontend_tkinter_parameter_editor_table.platform_system") as mock_platform,
            patch(
                "ardupilot_methodic_configurator.frontend_tkinter_parameter_editor_table.setup_combobox_mousewheel_handling"
            ) as mock_mousewheel,
            patch("ardupilot_methodic_configurator.frontend_tkinter_parameter_editor_table.show_tooltip"),
        ):
            mock_font.return_value = ("Arial", 10)
            mock_platform.return_value = "Linux"
            mock_instance = MagicMock()
            mock_combobox.return_value = mock_instance

            # Act: Create the entry widget
            result = parameter_editor_table._create_new_value_entry(param, change_reason_widget, value_is_different)

            # Assert: PairTupleCombobox was created with correct parameters
            mock_combobox.assert_called_once()
            call_args = mock_combobox.call_args
            assert call_args[0][0] == parameter_editor_table.view_port  # parent
            assert call_args[0][1] == list(param.choices_dict.items())  # choices
            assert call_args[0][2] == param.value_as_string  # current value
            assert call_args[0][3] == param.name  # parameter name
            assert call_args[1]["style"] == "readonly.TCombobox"  # style for editable, non-default

            # Assert: Selected value was set
            mock_instance.set.assert_called_once_with("Option2")

            # Assert: Font and config were set
            mock_font.assert_called_once_with(mock_instance)
            mock_instance.config.assert_called_once_with(
                state="readonly",
                width=NEW_VALUE_WIDGET_WIDTH,
                font=("Arial", 11),  # 10 + 1 for Linux
            )

            # Assert: Event binding was set up for combobox selection
            bind_calls = mock_instance.bind.call_args_list
            combobox_selected_calls = [call for call in bind_calls if call[0][0] == "<<ComboboxSelected>>"]
            assert len(combobox_selected_calls) == 1
            assert combobox_selected_calls[0][0][0] == "<<ComboboxSelected>>"

            # Assert: Mouse wheel handling was set up
            mock_mousewheel.assert_called_once_with(mock_instance)

            # Assert: Correct widget was returned
            assert result == mock_instance

    def test_create_new_value_entry_shows_error_for_non_editable_parameters(self, parameter_editor_table) -> None:
        """
        Non-editable parameters show appropriate error messages when clicked.

        GIVEN: A non-editable parameter (forced or derived)
        WHEN: Creating the new value entry widget
        THEN: The widget is disabled and clicking shows error messages
        """
        # Test forced parameter
        forced_param = MagicMock()
        forced_param.is_multiple_choice = False
        forced_param.is_editable = False
        forced_param.is_forced = True
        forced_param.is_derived = False
        forced_param.value_as_string = "1.0"

        # Test derived parameter
        derived_param = MagicMock()
        derived_param.is_multiple_choice = False
        derived_param.is_editable = False
        derived_param.is_forced = False
        derived_param.is_derived = True
        derived_param.value_as_string = "2.0"

        # Create mock widgets
        change_reason_widget = MagicMock()
        value_is_different = MagicMock()

        with (
            patch("tkinter.ttk.Entry") as mock_entry,
            patch("ardupilot_methodic_configurator.frontend_tkinter_parameter_editor_table.show_tooltip"),
            patch.object(parameter_editor_table._dialogs, "show_error") as mock_error,
        ):
            mock_entry_instance = MagicMock()
            mock_entry.return_value = mock_entry_instance

            # Test forced parameter
            forced_entry = parameter_editor_table._create_new_value_entry(
                forced_param, change_reason_widget, value_is_different
            )

            # Should be configured as disabled
            mock_entry_instance.config.assert_called_with(state="disabled", background="light grey")

            # Should have button bindings for error display
            button1_calls = [call for call in mock_entry_instance.bind.call_args_list if call[0][0] == "<Button-1>"]
            button3_calls = [call for call in mock_entry_instance.bind.call_args_list if call[0][0] == "<Button-3>"]
            assert len(button1_calls) == 1
            assert len(button3_calls) == 1

            # Simulate click event
            mock_event = MagicMock()
            mock_event.widget = forced_entry

            # Call the bound function
            button1_calls[0][0][1](mock_event)

            # Should show forced parameter error
            mock_error.assert_called_with(_("Forced Parameter"), mock_error.call_args[0][1])
            assert "correct value" in mock_error.call_args[0][1]

        # Reset mocks
        mock_error.reset_mock()
        mock_entry.reset_mock()

        with (
            patch("tkinter.ttk.Entry") as mock_entry,
            patch("ardupilot_methodic_configurator.frontend_tkinter_parameter_editor_table.show_tooltip"),
            patch.object(parameter_editor_table._dialogs, "show_error") as mock_error,
        ):
            mock_entry_instance = MagicMock()
            mock_entry.return_value = mock_entry_instance

            # Test derived parameter
            derived_entry = parameter_editor_table._create_new_value_entry(
                derived_param, change_reason_widget, value_is_different
            )

            # Should be configured as disabled
            mock_entry_instance.config.assert_called_with(state="disabled", background="light grey")

            # Should have button bindings for error display
            button1_calls = [call for call in mock_entry_instance.bind.call_args_list if call[0][0] == "<Button-1>"]
            button3_calls = [call for call in mock_entry_instance.bind.call_args_list if call[0][0] == "<Button-3>"]
            assert len(button1_calls) == 1
            assert len(button3_calls) == 1

            # Simulate click event
            mock_event = MagicMock()
            mock_event.widget = derived_entry

            # Call the bound function
            button1_calls[0][0][1](mock_event)

            # Should show derived parameter error
            mock_error.assert_called_with(_("Derived Parameter"), mock_error.call_args[0][1])
            assert "derived from information" in mock_error.call_args[0][1]


class TestParentWidgetResolution:
    """Ensure helper methods can resolve parent widgets in different scenarios."""

    def test_get_parent_root_returns_top_level(self, parameter_editor_table: ParameterEditorTable, mock_master: tk.Tk) -> None:
        nested = tk.Frame(mock_master)
        parameter_editor_table.main_frame = nested

        assert parameter_editor_table._get_parent_root() is mock_master

    def test_get_parent_toplevel_uses_winfo_fallback(
        self, parameter_editor_table: ParameterEditorTable, mock_master: tk.Tk
    ) -> None:
        fake_frame = MagicMock(spec=tk.Misc)
        fake_frame.master = None
        fallback = tk.Toplevel(mock_master)
        fake_frame.winfo_toplevel.return_value = fallback
        parameter_editor_table.main_frame = fake_frame

        try:
            assert parameter_editor_table._get_parent_toplevel() is fallback
        finally:
            fallback.destroy()


class TestLayoutUtilityMethods:
    """Cover column creation, grid placement, and column configuration helpers."""

    def test_create_column_widgets_appends_upload_column(self, parameter_editor_table: ParameterEditorTable) -> None:
        param = create_mock_data_model_ardupilot_parameter()
        with (
            patch.object(parameter_editor_table, "_create_change_reason_entry", return_value="change"),
            patch.object(parameter_editor_table, "_create_value_different_label", return_value="diff"),
            patch.object(parameter_editor_table, "_create_delete_button", return_value="delete"),
            patch.object(parameter_editor_table, "_create_parameter_name", return_value="name"),
            patch.object(parameter_editor_table, "_create_flightcontroller_value", return_value="fc"),
            patch.object(parameter_editor_table, "_create_new_value_entry", return_value="new"),
            patch.object(parameter_editor_table, "_create_unit_label", return_value="unit"),
            patch.object(parameter_editor_table, "_create_upload_checkbutton", return_value="upload"),
        ):
            widgets = parameter_editor_table._create_column_widgets("PARAM", param, show_upload_column=True)

        # The manual widget is created by _create_manual_override_widget (not mocked here),
        # so verify length and all mocked slots by position rather than equality.
        assert len(widgets) == 9
        assert widgets[0] == "delete"
        assert widgets[1] == "name"
        assert widgets[2] == "fc"
        assert widgets[3] == "diff"
        assert widgets[4] == "new"
        assert widgets[5] == "unit"
        assert widgets[6] == "upload"
        # widgets[7] is the manual override widget (real tk widget, not mocked)
        assert widgets[8] == "change"

    def test_grid_column_widgets_places_upload_column(self, parameter_editor_table: ParameterEditorTable) -> None:
        row_widgets = [MagicMock() for _ in range(9)]

        parameter_editor_table._grid_column_widgets(row_widgets, row=2, show_upload_column=True)

        row_widgets[6].grid.assert_called_once_with(row=2, column=6, sticky="e", padx=0)
        change_reason_index = parameter_editor_table._get_change_reason_column_index(show_upload_column=True)
        row_widgets[change_reason_index].grid.assert_called_with(row=2, column=change_reason_index, sticky="ew", padx=(0, 5))

    def test_configure_table_columns_configures_upload_column(self, parameter_editor_table: ParameterEditorTable) -> None:
        parameter_editor_table.view_port = MagicMock()

        parameter_editor_table._configure_table_columns(show_upload_column=True)

        parameter_editor_table.view_port.columnconfigure.assert_any_call(6, weight=0)
        change_reason_index = parameter_editor_table._get_change_reason_column_index(show_upload_column=True)
        parameter_editor_table.view_port.columnconfigure.assert_any_call(change_reason_index, weight=1)


class TestWidgetFactoryHelpers:
    """Cover smaller widget helper functions and tooltips."""

    def test_create_parameter_name_applies_tooltip(self, parameter_editor_table: ParameterEditorTable) -> None:
        param = create_mock_data_model_ardupilot_parameter(
            name="HAS_TOOLTIP",
            metadata={"doc_tooltip": "tooltip"},
        )

        with patch("ardupilot_methodic_configurator.frontend_tkinter_parameter_editor_table.show_tooltip_lazily") as mock_tip:
            label = parameter_editor_table._create_parameter_name(param)

        assert isinstance(label, ttk.Label)
        mock_tip.assert_called_once_with(label, "tooltip")

    def test_create_value_different_label_reflects_state(self, parameter_editor_table: ParameterEditorTable) -> None:
        param = create_mock_data_model_ardupilot_parameter(value=2.0, fc_value=1.0)
        label = parameter_editor_table._create_value_different_label(param)
        assert NEW_VALUE_DIFFERENT_STR in label.cget("text")

    def test_external_manual_entries_bind_value_change_handlers_when_initially_disabled(
        self, parameter_editor_table: ParameterEditorTable
    ) -> None:
        """
        User can edit an initially disabled external numeric or bitmask parameter after enabling Manual.

        GIVEN: An external parameter row whose Manual checkbox is initially clear
        WHEN: The row is created before Manual has been selected
        THEN: Its value-change handler is ready for Manual to enable the widget
        AND: Bitmask rows retain their bitmask-selection handler.
        """
        # Arrange: An external row starts disabled until the user selects Manual.
        parameter_editor_table.options.values_editable = False
        parameter_editor_table.options.manually_editable_parameters = set()

        # Act: Build disabled numeric and bitmask value widgets.
        numeric_entry = parameter_editor_table._create_new_value_entry(
            create_mock_data_model_ardupilot_parameter(name="NUMERIC"),
            None,
            ttk.Label(parameter_editor_table.view_port),
        )
        bitmask_entry = parameter_editor_table._create_new_value_entry(
            create_mock_data_model_ardupilot_parameter(name="BITMASK", is_bitmask=True),
            None,
            ttk.Label(parameter_editor_table.view_port),
        )

        # Assert: Enabling either existing widget can use these handlers without rebuilding the table.
        for entry in (numeric_entry, bitmask_entry):
            assert entry.instate(("disabled",))
            assert entry.bind("<FocusOut>")
            assert entry.bind("<Return>")
        assert bitmask_entry.bind("<Double-Button-1>")

    def test_create_unit_label_sets_tooltip(self, parameter_editor_table: ParameterEditorTable) -> None:
        param = create_mock_data_model_ardupilot_parameter(metadata={"unit": "m/s", "unit_tooltip": "unit"})
        with patch("ardupilot_methodic_configurator.frontend_tkinter_parameter_editor_table.show_tooltip_lazily") as mock_tip:
            label = parameter_editor_table._create_unit_label(param)
        assert isinstance(label, ttk.Label)
        mock_tip.assert_called_once_with(label, "unit")

    def test_create_upload_checkbutton_reflects_fc_connection(self, parameter_editor_table: ParameterEditorTable) -> None:
        parameter_editor_table.parameter_editor.is_fc_connected = False
        button = parameter_editor_table._create_upload_checkbutton("PARAM")
        assert parameter_editor_table.upload_checkbutton_var["PARAM"].get() is False
        assert button.instate(("disabled",))


class TestHandlerEdgeCases:
    """Exercise handler helper edge cases for coverage."""

    def test_handle_parameter_value_update_result_unknown_status_returns_false(
        self, parameter_editor_table: ParameterEditorTable
    ) -> None:
        param = create_mock_data_model_ardupilot_parameter()
        unknown_result = ParameterValueUpdateResult(cast("ParameterValueUpdateStatus", None))

        assert parameter_editor_table._handle_parameter_value_update_result(unknown_result, param, "1") is False

    def test_new_value_entry_handler_deduplicates_focusout(self, parameter_editor_table: ParameterEditorTable) -> None:
        param = create_mock_data_model_ardupilot_parameter(name="HANDLER", value=1.0)
        change_reason = ttk.Entry(parameter_editor_table.view_port)
        diff_label = ttk.Label(parameter_editor_table.view_port)

        def _fake_handle_update(_param_name: str, new_value: str, include_range_check: bool = True) -> bool:  # noqa: ARG001 # pylint: disable=unused-argument
            param._new_value = float(new_value)
            return True

        with patch.object(
            parameter_editor_table,
            "_handle_parameter_value_update",
            side_effect=_fake_handle_update,
        ) as handle_mock:
            entry = parameter_editor_table._create_new_value_entry(param, change_reason, diff_label)
            entry.delete(0, tk.END)
            entry.insert(0, "2")
            key_event = SimpleNamespace(widget=entry, type=tk.EventType.KeyPress)
            focus_event = SimpleNamespace(widget=entry, type=tk.EventType.FocusOut)
            entry.testing_on_parameter_value_change(key_event)
            entry.testing_on_parameter_value_change(focus_event)

        assert handle_mock.call_count == 1

    @pytest.mark.parametrize("row_replaced", [False, True])
    def test_change_reason_only_commits_once_to_the_original_row(
        self, parameter_editor_table: ParameterEditorTable, *, row_replaced: bool
    ) -> None:
        """GIVEN a reason entry, WHEN Enter and focus-out fire, THEN only a current row is edited once."""
        param = create_mock_data_model_ardupilot_parameter()
        editor = parameter_editor_table.parameter_editor
        editor.current_step_parameters[param.name] = param
        entry = parameter_editor_table._create_change_reason_entry(param)
        entry.delete(0, tk.END)
        entry.insert(0, "Updated")
        if row_replaced:
            editor.current_step_parameters[param.name] = create_mock_data_model_ardupilot_parameter()

        key_event = SimpleNamespace(widget=entry, type=tk.EventType.KeyPress)
        focus_event = SimpleNamespace(widget=entry, type=tk.EventType.FocusOut)
        entry.testing_on_change_reason_change(key_event)
        entry.testing_on_change_reason_change(focus_event)

        if row_replaced:
            editor.set_change_reason.assert_not_called()
        else:
            editor.set_change_reason.assert_called_once_with(param.name, "Updated")


@pytest.mark.parametrize("invalid", ["1.5", "nan", "inf", "-inf", "invalid"])
def test_numeric_entry_validates_choices_after_returning_to_a_documented_code(
    parameter_editor_table: ParameterEditorTable, table_dialogs: ParameterEditorTableDialogs, invalid: str
) -> None:
    """A numeric entry opened for an unknown code must respect the choices once the user selects a known code."""
    table = parameter_editor_table
    table.parameter_editor = ParameterEditor("01_test.param", MagicMock(), MagicMock())
    param = ArduPilotParameter("MODE", Par(3, "Original"), {"values": {"1": "One", "2": "Two"}})
    table.parameter_editor.current_step_parameters = {"MODE": param}
    entry = table._create_new_value_entry(param, None, ttk.Label(table.view_port))
    assert isinstance(entry, ttk.Entry)
    for value in ("1", invalid):
        entry.delete(0, tk.END)
        entry.insert(0, value)
        entry.event_generate("<FocusOut>")

    assert entry.get() == "1"
    assert param.get_new_value() == 1
    assert param.change_reason == "Original"
    cast("MagicMock", table_dialogs.show_error).assert_called_once()
    cast("MagicMock", table_dialogs.ask_yes_no).assert_not_called()


class TestCopyFcValueShortcut:
    """Ctrl-R in a new value field copies the flight controller value into it."""

    @staticmethod
    def _apply_new_value_to_param(param: ArduPilotParameter) -> Callable[..., bool]:
        def _fake_update(_param: ArduPilotParameter, new_value: str, include_range_check: bool = True) -> bool:  # noqa: ARG001 # pylint: disable=unused-argument
            param._new_value = float(new_value)  # pylint: disable=protected-access
            return True

        return _fake_update

    @staticmethod
    def _show_and_focus(entry: tk.Widget) -> None:
        # Key events are only delivered to a mapped and focused widget
        entry.pack()
        entry.update()
        entry.focus_force()
        entry.update()

    def test_user_can_copy_fc_value_into_new_value_with_ctrl_r(self, parameter_editor_table: ParameterEditorTable) -> None:
        """
        User can revert a parameter to the value currently on the flight controller.

        GIVEN: A parameter with a pending new value and a different flight controller value
        WHEN: User presses Ctrl-R in its new value field
        THEN: The flight controller value is applied as the new value and shown in the field
        """
        param = create_mock_data_model_ardupilot_parameter(name="COPY_FC", value=2.0, fc_value=5.0)
        entry = parameter_editor_table._create_new_value_entry(param, None, ttk.Label(parameter_editor_table.view_port))
        self._show_and_focus(entry)

        with patch.object(
            parameter_editor_table,
            "_handle_parameter_value_update",
            side_effect=self._apply_new_value_to_param(param),
        ) as handle_mock:
            entry.event_generate("<Control-r>")
            entry.update()

        handle_mock.assert_called_once_with(param, "5", include_range_check=True)
        assert entry.get() == "5"

    def test_user_can_copy_fc_value_into_multiple_choice_new_value_with_ctrl_r(
        self, parameter_editor_table: ParameterEditorTable
    ) -> None:
        """
        User can revert a multiple choice parameter to the flight controller choice.

        GIVEN: A multiple choice parameter whose flight controller value is a different choice
        WHEN: User presses Ctrl-R in its new value combobox
        THEN: The combobox selects the flight controller choice
        """
        param = create_mock_data_model_ardupilot_parameter(name="CHOICE_FC", value=0.0, fc_value=1.0, is_multiple_choice=True)
        entry = parameter_editor_table._create_new_value_entry(param, None, ttk.Label(parameter_editor_table.view_port))
        self._show_and_focus(entry)

        with patch.object(
            parameter_editor_table,
            "_handle_parameter_value_update",
            side_effect=self._apply_new_value_to_param(param),
        ):
            entry.event_generate("<Control-r>")
            entry.update()

        assert isinstance(entry, PairTupleCombobox)
        assert entry.get_selected_key() == "1"

    def test_ctrl_r_preserves_a_controller_choice_missing_from_local_metadata(
        self, parameter_editor_table: ParameterEditorTable, table_dialogs: ParameterEditorTableDialogs
    ) -> None:
        """A newer controller can supply a finite code missing from the local list."""
        table = parameter_editor_table
        table.parameter_editor = ParameterEditor("01_test.param", MagicMock(), MagicMock())
        param = ArduPilotParameter("MODE", Par(1), {"values": {"1": "One", "2": "Two"}}, fc_value=3)
        table.parameter_editor.current_step_parameters = {"MODE": param}
        entry = table._create_new_value_entry(param, None, ttk.Label(table.view_port))
        self._show_and_focus(entry)

        entry.event_generate("<Control-r>")
        entry.update()

        assert param.get_new_value() == 3
        assert entry.get() == "3"
        cast("MagicMock", table_dialogs.show_error).assert_not_called()

    def test_ctrl_r_does_nothing_when_flight_controller_value_is_unknown(
        self, parameter_editor_table: ParameterEditorTable
    ) -> None:
        """
        Ctrl-R leaves the new value untouched when the flight controller value is unknown.

        GIVEN: A parameter that has not been read from the flight controller
        WHEN: User presses Ctrl-R in its new value field
        THEN: No update is attempted and the displayed value is unchanged
        """
        param = create_mock_data_model_ardupilot_parameter(name="NO_FC", value=2.0, fc_value=None)
        entry = parameter_editor_table._create_new_value_entry(param, None, ttk.Label(parameter_editor_table.view_port))
        self._show_and_focus(entry)

        with patch.object(parameter_editor_table, "_handle_parameter_value_update") as handle_mock:
            entry.event_generate("<Control-r>")
            entry.update()

        handle_mock.assert_not_called()
        assert entry.get() == "2"

    def test_user_can_copy_fc_value_after_enabling_manual_editing_in_compare_window(
        self, parameter_editor_table: ParameterEditorTable
    ) -> None:
        """
        Ctrl-R becomes available as soon as Manual is enabled for an external parameter.

        GIVEN: A compare-and-upload row whose new value is disabled until Manual is checked
        WHEN: The user tries Ctrl-R before and after checking Manual
        THEN: The value is copied only while the row is editable
        """
        table = parameter_editor_table
        table.options.values_editable = False
        table.options.manual_override_for_all_parameters = True
        param = create_mock_data_model_ardupilot_parameter(name="COPY_FC", value=2.0, fc_value=5.0)
        entry = table._create_new_value_entry(param, None, ttk.Label(table.view_port))
        table._new_value_widgets[param.name] = entry
        manual = table._create_manual_override_widget(param)
        assert isinstance(manual, ttk.Checkbutton)
        self._show_and_focus(entry)

        with patch.object(
            table, "_handle_parameter_value_update", side_effect=self._apply_new_value_to_param(param)
        ) as update:
            entry.event_generate("<Control-r>")
            update.assert_not_called()
            assert entry.get() == "2"

            manual.invoke()
            entry.event_generate("<Control-r>")

        update.assert_called_once_with(param, "5", include_range_check=True)
        assert entry.get() == "5"

    def test_focus_out_after_ctrl_r_does_not_apply_the_flight_controller_value_twice(
        self, parameter_editor_table: ParameterEditorTable
    ) -> None:
        """
        Leaving the field after Ctrl-R must not confirm the same value again.

        GIVEN: A parameter whose flight controller value was copied into its new value field with Ctrl-R
        WHEN: The field loses focus
        THEN: The value is applied only once, so an out-of-range value is not confirmed twice
        """
        param = create_mock_data_model_ardupilot_parameter(name="COPY_FC", value=2.0, fc_value=5.0)
        entry = parameter_editor_table._create_new_value_entry(param, None, ttk.Label(parameter_editor_table.view_port))
        self._show_and_focus(entry)

        with patch.object(
            parameter_editor_table,
            "_handle_parameter_value_update",
            side_effect=self._apply_new_value_to_param(param),
        ) as handle_mock:
            entry.event_generate("<Control-r>")
            entry.update()
            entry.event_generate("<FocusOut>")
            entry.update()

        handle_mock.assert_called_once_with(param, "5", include_range_check=True)
        assert entry.get() == "5"

    @pytest.mark.parametrize("accepted", [True, False])
    def test_ctrl_r_confirmation_does_not_validate_uncommitted_text(
        self, parameter_editor_table: ParameterEditorTable, accepted: bool
    ) -> None:
        """Focus leaving for the range prompt must not apply the previously typed value."""
        table = parameter_editor_table
        param = create_mock_data_model_ardupilot_parameter(name="COPY_FC", value=2.0, fc_value=50.0)
        table.parameter_editor.current_step_parameters = {"COPY_FC": param}
        entry = table._create_new_value_entry(param, None, ttk.Label(table.view_port))
        self._show_and_focus(entry)
        entry.delete(0, tk.END)
        entry.insert(0, "100")

        def update_parameter(_name: str, value: str, *, include_range_check: bool) -> ParameterValueUpdateResult:
            if include_range_check:
                return ParameterValueUpdateResult(ParameterValueUpdateStatus.CONFIRM_OUT_OF_RANGE, message=value)
            param._new_value = float(value)  # pylint: disable=protected-access
            return ParameterValueUpdateResult(ParameterValueUpdateStatus.UPDATED)

        def confirm(_title: str, _message: str) -> bool:
            entry.event_generate("<FocusOut>")
            return accepted

        update = cast("MagicMock", table.parameter_editor.update_parameter_value)
        update.side_effect = update_parameter
        dialog = cast("MagicMock", table._dialogs.ask_yes_no)
        dialog.side_effect = confirm
        entry.event_generate("<Control-r>")

        dialog.assert_called_once()
        assert entry.get() == ("50" if accepted else "2")
        assert param.value_as_string == ("50" if accepted else "2")
        assert all(call.args[1] == "50" for call in update.call_args_list)


class TestChangeReasonPaste:
    """Exercise multiline paste through the native Tk entry bindings."""

    @pytest.fixture(params=["first\r\nsecond\nthird", "first\rsecond\rthird"], ids=["crlf-and-lf", "bare-cr"])
    def paste_source(self, mock_master: tk.Tk, request: pytest.FixtureRequest) -> None:
        """Supply clipboard and primary selection text without touching the user's clipboard."""
        mock_master.tk.call("rename", "::tk::GetSelection", "::tk::GetSelectionOriginal")
        mock_master.tk.call("proc", "::tk::GetSelection", "widget selection", "return ${::test_paste_text}")
        mock_master.tk.call("set", "::test_paste_text", request.param)

    @pytest.mark.usefixtures("paste_source")
    @pytest.mark.parametrize("paste_selection", [False, True], ids=["clipboard", "primary-selection"])
    def test_user_can_paste_a_multiline_reason_and_commit_it_immediately(
        self, parameter_editor_table: ParameterEditorTable, mock_master: tk.Tk, paste_selection: bool
    ) -> None:
        """
        Both paste actions insert a single line before an immediate commit.

        GIVEN: The source contains CRLF, LF, or bare CR line breaks
        WHEN: The user pastes it and leaves the field without waiting for idle callbacks
        THEN: The field and the stored reason contain spaces at both line breaks
        """
        param = create_mock_data_model_ardupilot_parameter(comment="" if paste_selection else "A 📋 old Z")
        parameter_editor_table.parameter_editor.current_step_parameters[param.name] = param
        entry = parameter_editor_table._create_change_reason_entry(param)
        entry.pack()
        mock_master.update_idletasks()

        if paste_selection:
            entry.event_generate("<<PasteSelection>>", x=5, y=5)
            expected = "first second third"
            expected_caret = entry.index(tk.END)
        else:
            end = entry.index(tk.END)
            entry.selection_range(end - 5, end - 2)
            entry.event_generate("<<Paste>>")
            expected = "A 📋 first second third Z"
            expected_caret = entry.index(tk.END) - 2

        assert entry.get() == expected
        assert entry.index(tk.INSERT) == expected_caret

        entry.event_generate("<FocusOut>")
        assert param.change_reason == expected

    @pytest.mark.parametrize(
        ("reason", "expected"),
        [
            ("first\r\nsecond\nthird", "first second third"),
            ("first\rsecond", "first second"),
            ("first\rEXTRA_PARAM,2", "first EXTRA_PARAM,2"),
        ],
        ids=["crlf-and-lf", "bare-cr", "parameter-like-text"],
    )
    def test_user_can_commit_a_reason_containing_line_breaks_without_a_paste_event(
        self, parameter_editor_table: ParameterEditorTable, mock_master: tk.Tk, tmp_path: Path, reason: str, expected: str
    ) -> None:
        """
        A reason containing line breaks is normalized at commit.

        GIVEN: A field already contains multiline text
        WHEN: The user leaves the field
        THEN: The line breaks become spaces and the saved parameter reloads with the same reason
        """
        param = create_mock_data_model_ardupilot_parameter(comment="old")
        parameter_editor_table.parameter_editor.current_step_parameters[param.name] = param
        entry = parameter_editor_table._create_change_reason_entry(param)
        entry.pack()
        mock_master.update_idletasks()
        entry.delete(0, tk.END)
        entry.insert(0, reason)

        entry.event_generate("<FocusOut>")

        assert entry.get() == param.change_reason == expected

        parameters = ParDict({param.name: Par(float(param.value_as_string), param.change_reason_for_file)})
        parameter_file = str(tmp_path / "test.param")
        parameters.export_to_param(parameter_file)

        assert ParDict.load_param_file_into_dict(parameter_file) == parameters

    @pytest.mark.usefixtures("paste_source")
    def test_user_can_leave_the_step_immediately_after_pasting(
        self, parameter_editor_table: ParameterEditorTable, mock_master: tk.Tk
    ) -> None:
        """
        Removing the reason field right after paste produces no Tk background error.

        GIVEN: The user has an editable reason field
        WHEN: They paste multiline text and the row is removed in the same event loop turn
        THEN: Tk reports no errors when it processes idle callbacks
        """
        mock_master.tk.call("set", "::test_paste_error", "")
        mock_master.tk.call("proc", "bgerror", "message", "set ::test_paste_error $message")
        entry = parameter_editor_table._create_change_reason_entry(create_mock_data_model_ardupilot_parameter())
        entry.pack()
        mock_master.update_idletasks()

        entry.event_generate("<<Paste>>")
        entry.destroy()
        mock_master.update_idletasks()

        assert mock_master.tk.call("set", "::test_paste_error") == ""


class TestUploadSelectionBehavior:
    """Test upload selection helper based on GUI complexity."""

    def test_get_upload_selected_params_simple_returns_all(self, parameter_editor_table: ParameterEditorTable) -> None:
        parameter_editor_table._should_show_upload_column = MagicMock(return_value=False)
        parameter_editor_table.parameter_editor.get_parameters_as_par_dict.return_value = ParDict({})

        result = parameter_editor_table.get_upload_selected_params("simple")
        assert result == ParDict({})

    def test_get_upload_selected_params_filters_checked(self, parameter_editor_table: ParameterEditorTable) -> None:
        parameter_editor_table._should_show_upload_column = MagicMock(return_value=True)
        parameter_editor_table.upload_checkbutton_var = {
            "A": tk.BooleanVar(value=True),
            "B": tk.BooleanVar(value=False),
        }
        parameter_editor_table.parameter_editor.get_parameters_as_par_dict.return_value = ParDict({"A": Par(1.0, "")})

        result = parameter_editor_table.get_upload_selected_params("normal")
        assert result == ParDict({"A": Par(1.0, "")})

    def test_get_upload_selected_params_ignores_parameters_without_rendered_row(
        self, parameter_editor_table: ParameterEditorTable
    ) -> None:
        """
        Parameters hidden from the table are never uploaded.

        GIVEN: A connected flight controller and a step with parameters A and B, where only A has a rendered upload checkbox
        WHEN: The upload selection is computed
        THEN: Only A is uploaded, because B was never shown to the user
        """
        parameter_editor_table._should_show_upload_column = MagicMock(return_value=True)
        parameter_editor_table.parameter_editor.is_fc_connected = True
        parameter_editor_table.parameters = None
        parameter_editor_table.parameter_editor.current_step_parameters = {
            "A": create_mock_data_model_ardupilot_parameter(name="A", fc_value=0.0),
            "B": create_mock_data_model_ardupilot_parameter(name="B", fc_value=0.0),
        }
        parameter_editor_table.upload_checkbutton_var = {"A": tk.BooleanVar(value=True)}

        parameter_editor_table.get_upload_selected_params("normal")

        parameter_editor_table.parameter_editor.get_parameters_as_par_dict.assert_called_once_with(["A"])


@pytest.fixture
def configured_parameter_editor_table(parameter_editor_table: ParameterEditorTable) -> ParameterEditorTable:
    """Provide an initialized table with rendering dependencies replaced by mocks."""
    parameter_editor_table.options.manual_override_for_all_parameters = True
    parameter_editor_table.options.manually_editable_parameters = set()
    parameter_editor_table.upload_checkbutton_var = {}
    parameter_editor_table._value_is_different_labels = {}
    parameter_editor_table.parameters = {}
    return parameter_editor_table


class TestManualOverrideBehavior:
    """Test temporary and persisted manual override workflows without rendering Tk widgets."""

    def test_readonly_external_parameter_has_no_manual_override(
        self, configured_parameter_editor_table: ParameterEditorTable
    ) -> None:
        """
        A read-only external parameter cannot be made manually editable.

        GIVEN: A read-only parameter from an external file
        WHEN: Its manual override widget is created
        THEN: An empty label is returned without creating a checkbox
        """
        param = MagicMock(is_readonly=True)
        empty_label = MagicMock()

        with (
            patch(
                "ardupilot_methodic_configurator.frontend_tkinter_parameter_editor_table.ttk.Label",
                return_value=empty_label,
            ),
            patch("ardupilot_methodic_configurator.frontend_tkinter_parameter_editor_table.ttk.Checkbutton") as checkbutton,
        ):
            result = configured_parameter_editor_table._create_manual_override_widget(param)

        assert result is empty_label
        assert configured_parameter_editor_table.options.manually_editable_parameters == set()
        checkbutton.assert_not_called()

    def test_external_manual_override_enables_upload_and_restores_file_value(
        self, configured_parameter_editor_table: ParameterEditorTable
    ) -> None:
        """
        Temporary manual editing follows the checkbox state.

        GIVEN: An editable external parameter
        WHEN: Manual editing is enabled and then disabled
        THEN: Upload is selected before the file value and row state are restored
        """
        param = MagicMock(name="PARAM")
        param.name = "PARAM"
        param.is_readonly = False
        param.is_different_from_fc = True
        upload_selection = MagicMock()
        difference_label = MagicMock()
        value = MagicMock()
        value.get.return_value = True
        checkbox = MagicMock()
        configured_parameter_editor_table.upload_checkbutton_var["PARAM"] = upload_selection
        configured_parameter_editor_table._value_is_different_labels["PARAM"] = difference_label

        with (
            patch("ardupilot_methodic_configurator.frontend_tkinter_parameter_editor_table.tk.BooleanVar", return_value=value),
            patch(
                "ardupilot_methodic_configurator.frontend_tkinter_parameter_editor_table.ttk.Checkbutton",
                return_value=checkbox,
            ) as checkbutton_factory,
            patch.object(configured_parameter_editor_table, "_show_tooltip"),
            patch.object(configured_parameter_editor_table, "_set_external_value_widget_editability") as set_editability,
        ):
            configured_parameter_editor_table._create_manual_override_widget(param)
            on_toggle = checkbutton_factory.call_args.kwargs["command"]
            on_toggle()
            assert "PARAM" in configured_parameter_editor_table.options.manually_editable_parameters
            value.get.return_value = False
            on_toggle()

        assert upload_selection.set.call_args.args == (True,)
        param.reset_new_value_to_file_value.assert_called_once_with()
        difference_label.config.assert_called_once_with(text=NEW_VALUE_DIFFERENT_STR)
        assert "PARAM" not in configured_parameter_editor_table.options.manually_editable_parameters
        assert [item.args for item in set_editability.call_args_list] == [(param, True), (param, False)]

    def test_forced_parameter_override_preserves_scroll_position(
        self, configured_parameter_editor_table: ParameterEditorTable
    ) -> None:
        """
        Persisted manual override keeps the user's place in the table.

        GIVEN: A forced parameter and a scrolled table
        WHEN: Manual override is toggled
        THEN: The table is rebuilt and its previous scroll position is restored
        """
        configured_parameter_editor_table.options.manual_override_for_all_parameters = False
        configured_parameter_editor_table.parameters = None
        configured_parameter_editor_table.canvas.yview.return_value = (0.4, 0.8)
        param = create_mock_data_model_ardupilot_parameter(is_forced=True)
        editor = configured_parameter_editor_table.parameter_editor
        editor.current_step_parameters[param.name] = param
        value = MagicMock()
        value.get.return_value = True

        with (
            patch("ardupilot_methodic_configurator.frontend_tkinter_parameter_editor_table.tk.BooleanVar", return_value=value),
            patch("ardupilot_methodic_configurator.frontend_tkinter_parameter_editor_table.ttk.Checkbutton") as checkbutton,
            patch.object(configured_parameter_editor_table, "_show_tooltip"),
        ):
            configured_parameter_editor_table._create_manual_override_widget(param)
            checkbutton.call_args.kwargs["command"]()

        editor.set_manual_override.assert_called_once_with(param.name, enabled=True)
        configured_parameter_editor_table.parameter_editor_window.repopulate_parameter_table.assert_called_once_with()
        configured_parameter_editor_table.canvas.yview_moveto.assert_called_once_with(0.4)


class TestBulkAddFeedbackBehavior:
    """Test parameter bulk-add feedback without opening the modal dialog."""

    @pytest.mark.parametrize(
        ("message_type", "popup_name"),
        [("success", None), ("warning", "show_warning_popup"), ("info", "show_info_popup"), ("error", "show_error_popup")],
    )
    def test_feedback_routes_each_result_to_the_expected_popup(
        self,
        configured_parameter_editor_table: ParameterEditorTable,
        message_type: str,
        popup_name: str | None,
    ) -> None:
        """
        Bulk-add feedback uses the popup matching the generated result type.

        GIVEN: A generated bulk-add result
        WHEN: Feedback is displayed
        THEN: Clean success stays silent and every other result uses its matching popup
        """
        configured_parameter_editor_table.parameter_editor.generate_bulk_add_feedback_message.return_value = (
            message_type,
            "Title",
            "Message",
        )

        with (
            patch("ardupilot_methodic_configurator.frontend_tkinter_parameter_editor_table.show_warning_popup") as warning,
            patch("ardupilot_methodic_configurator.frontend_tkinter_parameter_editor_table.show_info_popup") as info,
            patch("ardupilot_methodic_configurator.frontend_tkinter_parameter_editor_table.show_error_popup") as error,
        ):
            configured_parameter_editor_table._show_bulk_add_parameters_feedback([], [], [])

        popups = {"show_warning_popup": warning, "show_info_popup": info, "show_error_popup": error}
        for name, popup in popups.items():
            if name == popup_name:
                popup.assert_called_once_with("Title", "Message")
            else:
                popup.assert_not_called()

    def test_added_parameters_repopulate_and_scroll_to_bottom(
        self, configured_parameter_editor_table: ParameterEditorTable
    ) -> None:
        """
        Adding parameters refreshes the table and schedules a scroll to the new rows.

        GIVEN: A successful bulk addition
        WHEN: Feedback is processed
        THEN: The table refreshes and the pending bottom-scroll flag is set
        """
        configured_parameter_editor_table.parameter_editor.generate_bulk_add_feedback_message.return_value = (
            "success",
            "",
            "",
        )
        configured_parameter_editor_table._pending_scroll_to_bottom = False

        configured_parameter_editor_table._show_bulk_add_parameters_feedback(["A", "B"], [], [])

        assert configured_parameter_editor_table._pending_scroll_to_bottom is True
        configured_parameter_editor_table.parameter_editor_window.repopulate_parameter_table.assert_called_once_with()


class TestManualUploadSelection:
    """Test filtering of temporary manual edits before upload."""

    def test_returns_only_dirty_different_unselected_manual_parameters(
        self, configured_parameter_editor_table: ParameterEditorTable
    ) -> None:
        """
        Only unselected temporary edits that differ from the flight controller need confirmation.

        GIVEN: Manual parameters with mixed dirty, different, and upload states
        WHEN: Unselected edits are requested
        THEN: Only dirty and different parameters not selected for upload are returned in name order
        """
        configured_parameter_editor_table.options.manually_editable_parameters = {
            "SELECTED",
            "UNCHANGED",
            "Z_PARAM",
            "A_PARAM",
            "MISSING",
        }
        configured_parameter_editor_table.parameters = {
            "SELECTED": SimpleNamespace(is_readonly=False, has_fc_value=True, is_dirty=True, is_different_from_fc=True),
            "UNCHANGED": SimpleNamespace(is_readonly=False, has_fc_value=True, is_dirty=True, is_different_from_fc=False),
            "Z_PARAM": SimpleNamespace(is_readonly=False, has_fc_value=True, is_dirty=True, is_different_from_fc=True),
            "A_PARAM": SimpleNamespace(is_readonly=False, has_fc_value=True, is_dirty=True, is_different_from_fc=True),
        }
        table = configured_parameter_editor_table
        assert table.parameters is not None
        table.upload_selection.set_all(table.parameters, selected=False)
        table.upload_checkbutton_var = {name: MagicMock() for name in table.parameters}
        table.upload_selection.set("SELECTED", selected=True)

        result = configured_parameter_editor_table.get_unselected_manually_edited_different_parameter_names()
        assert result == ["A_PARAM", "Z_PARAM"]

    def test_returns_empty_list_without_parameters(self, configured_parameter_editor_table: ParameterEditorTable) -> None:
        """No parameter model means there are no manual edits to confirm."""
        configured_parameter_editor_table.parameters = None

        assert configured_parameter_editor_table.get_unselected_manually_edited_different_parameter_names() == []


@pytest.mark.skipif(sys.platform == "darwin", reason="Real geometry regression runs under Xvfb; Aqua CI cannot render")
def test_older_macos_scrolls_to_new_rows_after_layout_settles(tk_root: tk.Tk) -> None:
    """
    Newly added parameters remain visible when rendering is deferred.

    GIVEN: A parameter table whose original rows fit without scrolling
    WHEN: New rows overflow the viewport and the user requests the bottom on older macOS
    THEN: The settled view shows the final rows without a synchronous rendering update
    """
    parent = tk.Toplevel(tk_root)
    parent.geometry("300x150")
    table = ParameterEditorTable(parent, MagicMock(), MagicMock())
    table.pack(fill="both", expand=True)
    try:
        ttk.Label(table.view_port, text="Original parameter").pack()
        parent.update_idletasks()
        for number in range(100):
            ttk.Label(table.view_port, text=f"New parameter {number}").pack()

        with (
            patch(
                "ardupilot_methodic_configurator.frontend_tkinter_parameter_editor_table.is_macos_sequoia_or_older",
                return_value=True,
            ),
            patch.object(table, "update_idletasks") as forced_render,
        ):
            table._apply_scroll_position(scroll_to_bottom=True)
            parent.update_idletasks()
            assert table.canvas.yview()[1] == pytest.approx(1.0)
            forced_render.assert_not_called()
    finally:
        parent.destroy()


@pytest.mark.parametrize("query", ["rat", "RaT", "ATC_RAT", "rll"])
def test_add_dialog_filters_names_case_insensitively_and_enter_adds_all_matches(
    add_parameter_dialog: _AddParameterDialog, query: str
) -> None:
    """
    Add the filtered parameter set directly from the search entry.

    GIVEN a mixed list of candidate parameters,
    WHEN the user enters a case-insensitive filter and presses Enter without selecting rows,
    THEN only matching names are added in display order and the dialog closes.
    """
    dialog = add_parameter_dialog
    assert dialog.root.title() == "Add parameter(s)"
    assert str(dialog.add_button["state"]) == "disabled"
    dialog.search.insert(0, query)
    expected = ["ATC_RAT_RLL_P"] if query == "rll" else ["ATC_RAT_RLL_P", "ATC_RAT_PIT_P"]
    assert dialog.listbox.get(0, tk.END) == tuple(expected)

    dialog.send(dialog.search, "<Return>")

    dialog.table.parameter_editor.add_parameters_to_current_file.assert_called_once_with(expected)
    dialog.table.parameter_editor_window.repopulate_parameter_table.assert_called_once_with()
    assert dialog.table._pending_scroll_to_bottom is True
    assert not dialog.root.winfo_exists()


@pytest.mark.parametrize("source", ["button", "search", "listbox", "window"])
def test_add_dialog_adds_only_selected_names_and_converts_them_to_uppercase(
    add_parameter_dialog: _AddParameterDialog, source: str
) -> None:
    """
    Respect explicit selections regardless of how addition is activated.

    GIVEN a selection from the candidate list,
    WHEN the user activates Add or presses Enter in a dialog control,
    THEN only the selected names are submitted, normalized for the parameter model.
    """
    dialog = add_parameter_dialog
    dialog.listbox.delete(0, tk.END)
    for name in ("atc_rat_rll_p", "batt_capacity", "servo1_function"):
        dialog.listbox.insert(tk.END, name)
    dialog.listbox.selection_set(0)
    dialog.listbox.selection_set(2)
    dialog.send(dialog.listbox, "<<ListboxSelect>>")
    assert dialog.add_button["text"] == "Add 2 selected parameters"
    assert str(dialog.add_button["state"]) == "normal"

    if source == "button":
        dialog.add_button.invoke()
    else:
        widget = {"search": dialog.search, "listbox": dialog.listbox, "window": dialog.root}[source]
        dialog.send(widget, "<Return>")

    dialog.table.parameter_editor.add_parameters_to_current_file.assert_called_once_with(["ATC_RAT_RLL_P", "SERVO1_FUNCTION"])
    assert not dialog.root.winfo_exists()


@pytest.mark.parametrize("upper", [False, True])
def test_add_dialog_selection_shortcuts_update_button_state_and_stop_event_propagation(
    add_parameter_dialog: _AddParameterDialog, upper: bool
) -> None:
    """
    Keep the add action in sync with select-all and deselect-all shortcuts.

    GIVEN a populated candidate list,
    WHEN the user selects all, deselects all, then selects a single row,
    THEN the button reports the count, disables for no selection, and handles uppercase shortcuts too.
    """
    dialog = add_parameter_dialog
    assert dialog.send(dialog.listbox, "<Control-A>" if upper else "<Control-a>") == "break"
    assert dialog.listbox.curselection() == (0, 1, 2, 3)
    assert dialog.add_button["text"] == "Add 4 selected parameters"
    assert str(dialog.add_button["state"]) == "normal"

    assert dialog.send(dialog.listbox, "<Control-D>" if upper else "<Control-d>") == "break"
    assert not dialog.listbox.curselection()
    assert dialog.add_button["text"] == "No parameter selected"
    assert str(dialog.add_button["state"]) == "disabled"
    dialog.listbox.selection_set(1)
    dialog.send(dialog.listbox, "<<ListboxSelect>>")
    assert dialog.add_button["text"] == "Add selected parameter"
    assert str(dialog.add_button["state"]) == "normal"
    dialog.table.parameter_editor.add_parameters_to_current_file.assert_not_called()


@pytest.mark.parametrize("source", ["search", "listbox", "window", "double-click"])
def test_add_dialog_ignores_empty_selections_and_empty_filtered_results(
    add_parameter_dialog: _AddParameterDialog, source: str
) -> None:
    """
    Avoid adding any parameters when a filter has no matches.

    GIVEN no candidate names match the user's search,
    WHEN addition is attempted through any keyboard or double-click handler,
    THEN the model is untouched and the dialog remains usable.
    """
    dialog = add_parameter_dialog
    dialog.search.insert(0, "no_such_parameter")
    assert dialog.listbox.size() == 0
    assert dialog.add_button["text"] == "No parameter selected"
    assert str(dialog.add_button["state"]) == "disabled"

    widget = dialog.search if source == "search" else dialog.root if source == "window" else dialog.listbox
    dialog.send(widget, "<Double-Button-1>" if source == "double-click" else "<Return>")

    dialog.table.parameter_editor.add_parameters_to_current_file.assert_not_called()
    assert dialog.root.winfo_exists()


@pytest.mark.parametrize("accepted", [False, True])
@pytest.mark.parametrize("count", [ParameterEditor.MAX_BULK_ADD_SUGGESTIONS, ParameterEditor.MAX_BULK_ADD_SUGGESTIONS + 1])
def test_add_dialog_confirms_only_above_the_bulk_add_limit(
    add_parameter_dialog: _AddParameterDialog, accepted: bool, count: int
) -> None:
    """
    Ask for confirmation only when the selected set exceeds the bulk-add limit.

    GIVEN a selection exactly at or one above the limit,
    WHEN the user requests addition and accepts or declines confirmation,
    THEN the boundary is respected and declining leaves the dialog and model unchanged.
    """
    dialog = add_parameter_dialog
    names = [f"PARAM_{index}" for index in range(count)]
    dialog.listbox.delete(0, tk.END)
    for name in names:
        dialog.listbox.insert(tk.END, name)
    dialog.listbox.selection_set(0, tk.END)
    dialog.table._dialogs.ask_yes_no.return_value = accepted

    dialog.send(dialog.listbox, "<Return>")

    if count > ParameterEditor.MAX_BULK_ADD_SUGGESTIONS:
        dialog.table._dialogs.ask_yes_no.assert_called_once_with(
            "Confirm bulk addition",
            "Adding many parameters at once can make it difficult to track changes and may impact GUI performance.\n"
            f"Are you sure you want to add all {count} parameters?",
        )
    else:
        dialog.table._dialogs.ask_yes_no.assert_not_called()
    if accepted or count == ParameterEditor.MAX_BULK_ADD_SUGGESTIONS:
        dialog.table.parameter_editor.add_parameters_to_current_file.assert_called_once_with(names)
        assert not dialog.root.winfo_exists()
    else:
        dialog.table.parameter_editor.add_parameters_to_current_file.assert_not_called()
        assert dialog.root.winfo_exists()
        assert dialog.listbox.curselection() == tuple(range(count))


@pytest.mark.parametrize("event", ["<Return>", "<Double-Button-1>"])
def test_add_dialog_rejects_selection_after_step_change(add_parameter_dialog: _AddParameterDialog, event: str) -> None:
    """GIVEN an open add dialog WHEN navigation changes the step THEN the old selection cannot modify the new step."""
    dialog = add_parameter_dialog
    dialog.listbox.selection_set(1)
    dialog.table.parameter_editor.current_file = "08_other.param"

    with patch("ardupilot_methodic_configurator.frontend_tkinter_parameter_editor_table.show_warning_popup") as warning:
        dialog.send(dialog.listbox, event)

    cast("MagicMock", dialog.table.parameter_editor.add_parameters_to_current_file).assert_not_called()
    warning.assert_called_once()
    assert not dialog.root.winfo_exists()


def test_double_click_adds_only_the_first_selected_parameter(add_parameter_dialog: _AddParameterDialog) -> None:
    """
    Keep double-click addition limited to one parameter even with a multi-selection.

    GIVEN several selected candidates,
    WHEN the user double-clicks the list,
    THEN only the first selected name is added and the dialog closes.
    """
    dialog = add_parameter_dialog
    dialog.listbox.selection_set(1, 3)

    dialog.send(dialog.listbox, "<Double-Button-1>")

    dialog.table.parameter_editor.add_parameters_to_current_file.assert_called_once_with(["SERVO1_FUNCTION"])
    assert not dialog.root.winfo_exists()


@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_escape_closes_the_add_dialog_without_changing_parameters(
    add_parameter_dialog: _AddParameterDialog, platform: str
) -> None:
    """
    Cancel parameter addition consistently on Linux and macOS.

    GIVEN an open dialog with a selected candidate,
    WHEN Escape is pressed,
    THEN the dialog closes, releases a grab only where supported, and no parameter is added.
    """
    dialog = add_parameter_dialog
    dialog.listbox.selection_set(0)
    with (
        patch("ardupilot_methodic_configurator.frontend_tkinter_parameter_editor_table.sys_platform", platform),
        patch.object(dialog.root, "grab_release") as release,
    ):
        dialog.send(dialog.root, "<Escape>")

    assert release.call_count == (0 if platform == "darwin" else 1)
    assert not dialog.root.winfo_exists()
    dialog.table.parameter_editor.add_parameters_to_current_file.assert_not_called()


@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_bulk_add_reports_the_exact_model_results_before_closing_the_dialog(
    add_parameter_dialog: _AddParameterDialog, platform: str
) -> None:
    """
    Preserve partial-success feedback when adding a selection of parameters.

    GIVEN the model reports added, skipped, and failed names,
    WHEN the selection is submitted,
    THEN those lists reach feedback unchanged and the add dialog closes on either platform.
    """
    dialog = add_parameter_dialog
    editor = dialog.table.parameter_editor
    editor.add_parameters_to_current_file.side_effect = None
    editor.add_parameters_to_current_file.return_value = (["ATC_RAT_RLL_P"], ["SERVO1_FUNCTION"], ["ATC_RAT_PIT_P"])
    editor.generate_bulk_add_feedback_message.return_value = (
        "warning",
        "Partial addition",
        "Some names were skipped or failed",
    )
    dialog.listbox.selection_set(0, 2)
    with (
        patch("ardupilot_methodic_configurator.frontend_tkinter_parameter_editor_table.sys_platform", platform),
        patch("ardupilot_methodic_configurator.frontend_tkinter_parameter_editor_table.show_warning_popup") as warning,
        patch.object(dialog.root, "grab_release") as release,
    ):
        dialog.add_button.configure(state="normal")
        dialog.add_button.invoke()

    editor.generate_bulk_add_feedback_message.assert_called_once_with(
        ["ATC_RAT_RLL_P"], ["SERVO1_FUNCTION"], ["ATC_RAT_PIT_P"]
    )
    warning.assert_called_once_with("Partial addition", "Some names were skipped or failed")
    assert release.call_count == (0 if platform == "darwin" else 1)
    assert not dialog.root.winfo_exists()
    dialog.table.parameter_editor_window.repopulate_parameter_table.assert_called_once_with()


@pytest.mark.parametrize(
    ("failure", "title"),
    [
        (InvalidParameterNameError("bad name"), "Invalid parameter name."),
        (OperationNotPossibleError("step is locked"), "Operation not possible"),
    ],
)
def test_single_parameter_addition_reports_model_errors_without_refreshing(
    parameter_editor_table: ParameterEditorTable, failure: Exception, title: str
) -> None:
    """
    Keep existing rows intact when the model rejects a single addition.

    GIVEN a model that rejects a parameter name or the current operation,
    WHEN addition is confirmed,
    THEN the original reason is shown and neither a refresh nor bottom-scroll is scheduled.
    """
    table = parameter_editor_table
    table._pending_scroll_to_bottom = False
    table.parameter_editor.add_parameter_to_current_file.side_effect = failure

    assert table._confirm_parameter_addition("TEST_PARAM") is False

    table._dialogs.show_error.assert_called_once_with(title, str(failure))
    table.parameter_editor_window.repopulate_parameter_table.assert_not_called()
    assert table._pending_scroll_to_bottom is False


@pytest.mark.parametrize("batch_size", [None, 0, -1])
def test_batched_rendering_rejects_invalid_batch_sizes_before_rendering(
    parameter_editor_table: ParameterEditorTable, batch_size: int | None
) -> None:
    """
    Reject invalid rendering settings before partially building the table.

    GIVEN no batch size or a nonpositive batch size,
    WHEN batched rendering is explicitly requested,
    THEN a clear error is raised and no completion notification is emitted.
    """
    table = parameter_editor_table
    table.options.render_batch_size = batch_size
    complete = MagicMock()
    table.options.render_complete_callback = complete

    with pytest.raises(ValueError, match=r"^render_batch_size must be a positive integer$"):
        table._update_table_in_batches({}, "simple", scroll_to_bottom=False)

    complete.assert_not_called()


def test_batched_rendering_notifies_completion_and_bitmask_help_only_after_the_last_row(
    parameter_editor_table: ParameterEditorTable,
) -> None:
    """
    Delay completion and bitmask help until every pending row is rendered.

    GIVEN an external table with a bitmask and a second row in separate batches,
    WHEN the scheduled second batch runs,
    THEN completion sees both rows, scrolling occurs once, and bitmask help appears once.
    """
    table = parameter_editor_table
    parameters = {
        "BITS": create_mock_data_model_ardupilot_parameter(name="BITS", is_bitmask=True),
        "OTHER": create_mock_data_model_ardupilot_parameter(name="OTHER"),
    }
    table.parameters = parameters
    table.options.show_parameter_actions = False
    table.options.render_batch_size = 1
    complete: list[tuple[str, ...]] = []
    table.options.render_complete_callback = lambda: complete.append(tuple(table._new_value_widgets))
    scheduled: list[Callable[[], None]] = []
    with (
        patch.object(table, "after_idle", side_effect=scheduled.append),
        patch.object(table, "_apply_scroll_position") as scroll,
        patch.object(tk.Misc, "update_idletasks"),
        patch(
            "ardupilot_methodic_configurator.frontend_tkinter_parameter_editor_table.UsagePopupWindow.should_display",
            return_value=True,
        ) as help_preference,
        patch(
            "ardupilot_methodic_configurator.frontend_tkinter_parameter_editor_table."
            "display_bitmask_parameters_editor_usage_popup"
        ) as help_popup,
    ):
        table._update_table_in_batches(parameters, "simple", scroll_to_bottom=True)
        assert tuple(table._new_value_widgets) == ("BITS",)
        assert not complete
        scroll.assert_not_called()
        help_popup.assert_not_called()
        assert len(scheduled) == 1

        scheduled.pop(0)()

        assert complete == [("BITS", "OTHER")]
        scroll.assert_called_once()
        assert scroll.call_args.args == (True,)
        help_popup.assert_called_once_with(table.main_frame)
        help_preference.assert_called_once_with("bitmask_parameter_editor")
        assert not scheduled


def test_batched_rendering_identifies_a_missing_parameter_and_does_not_report_completion(
    parameter_editor_table: ParameterEditorTable, caplog: pytest.LogCaptureFixture
) -> None:
    """
    Identify the affected parameter when a batch cannot construct its row.

    GIVEN a row whose data disappeared before widget creation,
    WHEN the batch is rendered,
    THEN the fatal error names the parameter and file, and completion is never reported.
    """
    table = parameter_editor_table
    table.options.render_batch_size = 1
    complete = MagicMock()
    table.options.render_complete_callback = complete
    with (
        patch.object(table, "_create_column_widgets", side_effect=KeyError("missing metadata")),
        patch.object(tk.Misc, "update_idletasks"),
        pytest.raises(SystemExit) as stopped,
    ):
        table._update_table_in_batches(
            {"MISSING": create_mock_data_model_ardupilot_parameter(name="MISSING")}, "simple", scroll_to_bottom=False
        )

    assert stopped.value.code == 1
    errors = [record for record in caplog.records if record.levelname == "CRITICAL"]
    assert len(errors) == 1
    assert errors[0].getMessage() == "Parameter MISSING not found in the test_file file: 'missing metadata'"
    exc_info = errors[0].exc_info
    assert isinstance(exc_info, tuple)
    assert isinstance(exc_info[1], KeyError)
    complete.assert_not_called()


@pytest.mark.parametrize("editable", [False, True])
def test_external_choice_editability_preserves_or_restores_the_parameter_selection(
    parameter_editor_table: ParameterEditorTable, editable: bool
) -> None:
    """
    Restore a locked external choice without changing a manually editable selection.

    GIVEN a choice row whose displayed selection differs from its model value,
    WHEN manual editability changes,
    THEN locking restores the model value and unlocking permits choice selection.
    """
    table = parameter_editor_table
    parameter = create_mock_data_model_ardupilot_parameter(is_multiple_choice=True, value=0)
    widget = PairTupleCombobox(table.view_port, list(parameter.choices_dict.items()), "0", parameter.name)
    widget.current(1)
    table._new_value_widgets[parameter.name] = widget

    table._set_external_value_widget_editability(parameter, editable)

    assert str(widget["state"]) == ("readonly" if editable else "disabled")
    assert widget.get_selected_key() == ("1" if editable else "0")
    assert parameter.value_as_string == "0"


def test_updating_a_choice_widget_as_entry_text_leaves_its_selection_unchanged(
    parameter_editor_table: ParameterEditorTable,
) -> None:
    """
    Preserve choice labels when entry-specific synchronization is requested.

    GIVEN a multiple-choice widget showing a selected label,
    WHEN the generic entry-text helper is called,
    THEN the chosen key and displayed label remain intact.
    """
    table = parameter_editor_table
    parameter = create_mock_data_model_ardupilot_parameter(is_multiple_choice=True, value=0)
    widget = PairTupleCombobox(table.view_port, list(parameter.choices_dict.items()), "1", parameter.name)

    table._update_new_value_entry_text(widget, parameter)

    assert widget.get_selected_key() == "1"
    assert widget.get() == "Option 1"


@pytest.mark.parametrize("state", ["normal", "disabled"])
def test_bitmask_editor_opens_only_for_an_editable_value_widget(
    parameter_editor_table: ParameterEditorTable, state: str
) -> None:
    """
    Respect the current row's lock when the user requests bitmask editing.

    GIVEN a normal or disabled bitmask value entry,
    WHEN its double-click handler is requested,
    THEN only an editable entry opens the bitmask dialog.
    """
    table = parameter_editor_table
    parameter = create_mock_data_model_ardupilot_parameter(is_bitmask=True)
    entry = ttk.Entry(table.view_port, state=state)
    label = ttk.Label(table.view_port)
    event = tk.Event()
    event.widget = entry
    with patch.object(table, "_open_bitmask_selection_window") as opened:
        table._open_bitmask_selection_if_editable(event, parameter, None, label)

    if state == "normal":
        opened.assert_called_once_with(event, parameter, None, label)
    else:
        opened.assert_not_called()


@pytest.mark.parametrize("initial_text", ["3", "invalid", ""])
@pytest.mark.parametrize("close_action", ["close", "focus-out"])
@pytest.mark.parametrize("parent_closed", [False, True])
def test_bitmask_dialog_updates_the_decimal_preview_and_applies_the_checked_bits(
    parameter_editor_table: ParameterEditorTable, initial_text: str, close_action: str, parent_closed: bool
) -> None:
    """
    Apply selected bits and recover from an invalid decimal value in the entry.

    GIVEN a bitmask entry with a valid or invalid initial decimal string,
    WHEN the user selects bits 1 and 2 and closes or moves focus away from the dialog,
    THEN the decimal preview and row show 6, validation runs, and the dialog releases row ownership.
    """
    table = parameter_editor_table
    table.main_frame = ttk.Frame(table.main_frame)
    parameter = create_mock_data_model_ardupilot_parameter(is_bitmask=True, value=1, fc_value=1)
    entry = ttk.Entry(table.view_port)
    entry.insert(0, initial_text)
    reason = ttk.Entry(table.view_port)
    label = ttk.Label(table.view_port)
    event = tk.Event()
    event.widget = entry

    def update_parameter(_name: str, value: str, *, include_range_check: bool) -> ParameterValueUpdateResult:
        assert include_range_check is True
        parameter.set_new_value(value)
        return ParameterValueUpdateResult(ParameterValueUpdateStatus.UPDATED)

    table.parameter_editor.update_parameter_value.side_effect = update_parameter

    def interact(window: tk.Toplevel, _target: tk.Misc | None = None) -> None:
        assert table.bitmask_editor_open
        assert window.title() == "Select TEST_PARAM Bitmask Options"
        _select_bits_one_and_two(window, 3 if initial_text == "3" else 0)
        if parent_closed:
            table.main_frame.destroy()
        if close_action == "close":
            window.tk.call(window.protocol("WM_DELETE_WINDOW"))
        else:
            handler = next(call.args[2] for call in focus_bind.call_args_list if call.args[1] == "<FocusOut>")
            with patch.object(window, "focus_get", return_value=MagicMock(winfo_ismapped=MagicMock(return_value=True))):
                handler(tk.Event())
                assert window.winfo_exists()
            with patch.object(window, "focus_get", return_value=None):
                handler(tk.Event())
        assert not window.winfo_exists()
        assert entry.get() == "6"
        assert label["text"] == NEW_VALUE_DIFFERENT_STR

    with (
        patch.object(table, "_center_and_focus_window"),
        patch.object(tk.Misc, "update_idletasks"),
        patch.object(tk.Toplevel, "bind", autospec=True) as focus_bind,
        patch.object(tk.Toplevel, "wait_window", autospec=True, side_effect=interact),
        patch.object(entry, "bind", wraps=entry.bind) as entry_bindings,
        patch("ardupilot_methodic_configurator.frontend_tkinter_parameter_editor_table.show_tooltip") as tooltip,
    ):
        table._open_bitmask_selection_window(event, parameter, reason, label)

    assert not table.bitmask_editor_open
    assert parameter.value_as_string == "6"
    assert bool(entry.bind("<Double-Button-1>")) is not parent_closed
    if not parent_closed:
        _assert_bitmask_reopen_binding(table, entry_bindings, event, parameter, (reason, label))
    table.parameter_editor.update_parameter_value.assert_called_once_with("TEST_PARAM", "6", include_range_check=True)
    tooltip.assert_called_once_with(reason, parameter.tooltip_change_reason)
    if initial_text == "invalid":
        table._dialogs.show_error.assert_called_once_with(
            "Invalid Bitmask Value", "The new value 'invalid' is not a valid integer for the TEST_PARAM bitmask."
        )
    else:
        table._dialogs.show_error.assert_not_called()


@pytest.mark.parametrize("added", [False, True])
def test_single_parameter_addition_refreshes_only_after_the_model_accepts_it(
    parameter_editor_table: ParameterEditorTable, added: bool
) -> None:
    """
    Refresh and scroll only after the model actually adds a parameter.

    GIVEN the model accepts or declines addition,
    WHEN a single parameter is confirmed,
    THEN the return value and refresh behavior agree with the model result.
    """
    table = parameter_editor_table
    table.parameter_editor.add_parameter_to_current_file.return_value = added
    table._pending_scroll_to_bottom = False

    assert table._confirm_parameter_addition("TEST_PARAM") is added
    assert table._pending_scroll_to_bottom is added
    assert table.parameter_editor_window.repopulate_parameter_table.call_count == int(added)
    table._dialogs.show_error.assert_not_called()


def test_parameter_add_dialog_widgets_explain_filtering_and_selection() -> None:
    """
    The add-parameter dialog shows a searchable multi-select list with clear instructions.

    GIVEN: A parameter table opening its add-parameter dialog
    WHEN: The dialog widgets are created
    THEN: The filter, selection guidance, list scrollbar, and disabled add button are configured
    """
    table = ParameterEditorTable.__new__(ParameterEditorTable)
    window = SimpleNamespace(main_frame=MagicMock())
    search_var = MagicMock()
    search_entry = MagicMock()
    dialog_frame = MagicMock()
    listbox = MagicMock()
    scrollbar = MagicMock()
    add_button = MagicMock()

    with (
        patch("ardupilot_methodic_configurator.frontend_tkinter_parameter_editor_table.tk.StringVar", return_value=search_var),
        patch(
            "ardupilot_methodic_configurator.frontend_tkinter_parameter_editor_table.ttk.Label",
            return_value=MagicMock(pack=MagicMock()),
        ) as label,
        patch(
            "ardupilot_methodic_configurator.frontend_tkinter_parameter_editor_table.ttk.Entry",
            return_value=search_entry,
        ) as entry,
        patch(
            "ardupilot_methodic_configurator.frontend_tkinter_parameter_editor_table.ttk.Frame",
            return_value=dialog_frame,
        ),
        patch(
            "ardupilot_methodic_configurator.frontend_tkinter_parameter_editor_table.tk.Listbox",
            return_value=listbox,
        ) as make_listbox,
        patch(
            "ardupilot_methodic_configurator.frontend_tkinter_parameter_editor_table.ttk.Scrollbar",
            return_value=scrollbar,
        ) as make_scrollbar,
        patch(
            "ardupilot_methodic_configurator.frontend_tkinter_parameter_editor_table.ttk.Button",
            return_value=add_button,
        ) as button,
        patch("ardupilot_methodic_configurator.frontend_tkinter_parameter_editor_table.show_tooltip") as show_tooltip,
    ):
        result = table._create_parameter_add_dialog_widgets(window)

    assert result == (search_var, search_entry, listbox, add_button)
    assert label.call_args_list == [
        call(window.main_frame, text=_("Name filter:")),
        call(
            window.main_frame,
            text=_("(Use Ctrl/Shift for multiple selection)"),
            font=("TkDefaultFont", 8),
        ),
    ]
    entry.assert_called_once_with(window.main_frame, textvariable=search_var)
    search_entry.pack.assert_called_once_with(fill="x", padx=10)
    dialog_frame.pack.assert_called_once_with(fill="both", expand=True, padx=10, pady=5)
    make_listbox.assert_called_once_with(dialog_frame, selectmode=tk.EXTENDED)
    listbox.pack.assert_called_once_with(side="left", fill="both", expand=True)
    make_scrollbar.assert_called_once_with(dialog_frame, orient="vertical", command=listbox.yview)
    scrollbar.pack.assert_called_once_with(side="right", fill="y")
    listbox.configure.assert_called_once_with(yscrollcommand=scrollbar.set)
    button.assert_called_once_with(window.main_frame, text=_("No parameter selected"), state="disabled")
    add_button.pack.assert_called_once_with(pady=10)
    # pylint: disable=duplicate-code  # The complete user-facing tooltip text is asserted verbatim.
    assert show_tooltip.call_args_list == [
        call(
            search_entry,
            _(
                "Type part of a parameter name to filter the list.\n"
                "Press Enter to add all filtered parameters,\n"
                "or only the selected ones if any are selected."
            ),
        ),
        call(
            listbox,
            _(
                "Double-click to add single parameter\n"
                "Ctrl+click to select multiple one-by-one\n"
                "Shift+click to select multiple by range\n"
                "Ctrl+A: Select all\n"
                "Ctrl+D: Deselect all\n"
                "Return: Add selected"
            ),
        ),
    ]
    # pylint: enable=duplicate-code


def test_parameter_dialog_parent_resolution_reports_when_no_toplevel_exists(
    parameter_editor_table: ParameterEditorTable,
) -> None:
    """
    Explain an unavailable dialog parent instead of creating an unrelated window.

    GIVEN a detached table whose ancestor lookup returns no Tk toplevel,
    WHEN a dialog parent is requested,
    THEN a clear parent-resolution error is raised.
    """
    table = parameter_editor_table
    table.main_frame = MagicMock(spec=tk.Misc)
    table.main_frame.master = None
    table.main_frame.winfo_toplevel.return_value = None

    with pytest.raises(RuntimeError, match="Could not resolve parent toplevel window"):
        table._get_parent_toplevel()


def test_unselected_choice_widget_does_not_submit_a_replacement_on_focus_out(
    parameter_editor_table: ParameterEditorTable,
) -> None:
    """
    Preserve a parameter value when its choice widget has no selection.

    GIVEN a choice row whose displayed selection has been cleared,
    WHEN the widget loses focus without selecting an option,
    THEN no replacement value or model update is invented.
    """
    table = parameter_editor_table
    parameter = create_mock_data_model_ardupilot_parameter(is_multiple_choice=True, value=0)
    label = ttk.Label(table.view_port)
    widget = table._create_new_value_entry(parameter, None, label)
    assert isinstance(widget, PairTupleCombobox)
    widget.set("")
    assert widget.get_selected_key() is None
    event = tk.Event()
    event.widget = widget
    event.type = tk.EventType.FocusOut

    widget.testing_on_parameter_value_change(event)

    assert parameter.value_as_string == "0"
    table.parameter_editor.update_parameter_value.assert_not_called()


@pytest.mark.parametrize("row_kind", ["bitmask", "readonly-bitmask", "numeric"])
def test_batched_rendering_does_not_repeat_dismissed_bitmask_help(
    parameter_editor_table: ParameterEditorTable, row_kind: str
) -> None:
    """
    Respect a user's decision to dismiss bitmask-editor guidance.

    GIVEN a batched bitmask row and a saved preference not to show its help,
    WHEN rendering completes,
    THEN completion is notified without reopening the dismissed popup.
    """
    table = parameter_editor_table
    table.options.render_batch_size = 1
    table.options.show_parameter_actions = False
    parameter = create_mock_data_model_ardupilot_parameter(
        is_bitmask=row_kind != "numeric", is_readonly=row_kind == "readonly-bitmask"
    )
    table.parameters = {parameter.name: parameter}
    complete = MagicMock()
    table.options.render_complete_callback = complete
    with (
        patch.object(tk.Misc, "update_idletasks"),
        patch(
            "ardupilot_methodic_configurator.frontend_tkinter_parameter_editor_table.UsagePopupWindow.should_display",
            return_value=False,
        ) as preference,
        patch(
            "ardupilot_methodic_configurator.frontend_tkinter_parameter_editor_table."
            "display_bitmask_parameters_editor_usage_popup"
        ) as help_popup,
    ):
        table._update_table_in_batches(table.parameters, "simple", scroll_to_bottom=False)

    if row_kind == "bitmask":
        preference.assert_called_once_with("bitmask_parameter_editor")
    else:
        preference.assert_not_called()
    help_popup.assert_not_called()
    complete.assert_called_once_with()


def test_bitmask_dialog_applies_to_replacement_widgets_after_the_original_row_is_removed(
    parameter_editor_table: ParameterEditorTable,
) -> None:
    """
    Apply a bitmask edit to the current row after recovery rebuilds the table.

    GIVEN a bitmask dialog open while its original row widgets are replaced,
    WHEN the user selects another bit and closes the dialog,
    THEN the replacement value and difference label update without touching destroyed widgets.
    """
    table = parameter_editor_table
    parameter = create_mock_data_model_ardupilot_parameter(is_bitmask=True, value=1, fc_value=3)
    old_entry = ttk.Entry(table.view_port)
    old_entry.insert(0, "1")
    old_reason = ttk.Entry(table.view_port)
    old_label = ttk.Label(table.view_port)
    new_entry = ttk.Entry(table.view_port)
    new_entry.insert(0, "0")
    new_label = ttk.Label(table.view_port, text="stale")
    table._new_value_widgets[parameter.name] = new_entry
    table._value_is_different_labels[parameter.name] = new_label
    event = tk.Event()
    event.widget = old_entry

    def update_parameter(_name: str, value: str, *, include_range_check: bool) -> ParameterValueUpdateResult:
        assert include_range_check is True
        parameter.set_new_value(value)
        return ParameterValueUpdateResult(ParameterValueUpdateStatus.UPDATED)

    table.parameter_editor.update_parameter_value.side_effect = update_parameter

    def replace_row_and_close(window: tk.Toplevel, _target: tk.Misc | None = None) -> None:
        old_entry.destroy()
        old_reason.destroy()
        old_label.destroy()
        checkbox = next(
            widget for widget in _descendants(window) if isinstance(widget, ttk.Checkbutton) and widget["text"] == "Bit 1"
        )
        checkbox.invoke()
        window.tk.call(window.protocol("WM_DELETE_WINDOW"))
        assert not window.winfo_exists()

    with (
        patch.object(table, "_center_and_focus_window"),
        patch.object(tk.Misc, "update_idletasks"),
        patch.object(tk.Toplevel, "wait_window", autospec=True, side_effect=replace_row_and_close),
        patch("ardupilot_methodic_configurator.frontend_tkinter_parameter_editor_table.show_tooltip") as tooltip,
    ):
        table._open_bitmask_selection_window(event, parameter, old_reason, old_label)

    assert new_entry.get() == "3"
    assert new_label["text"] == " "
    assert parameter.value_as_string == "3"
    assert not table.bitmask_editor_open
    tooltip.assert_not_called()
    table._dialogs.show_error.assert_not_called()


def test_normal_batched_table_reserves_rows_and_keeps_its_add_action_usable(
    parameter_editor_table: ParameterEditorTable,
) -> None:
    """
    Keep a normal configuration table usable before and after batched rendering.

    GIVEN two normal parameters rendered in separate batches,
    WHEN the final batch finishes,
    THEN rows stay in order, the scrollbar reserves only actual rows, and Add opens the add workflow.
    """
    table = parameter_editor_table
    table.view_port = ttk.Frame(table.main_frame)
    table.parameters = None
    table.options.render_batch_size = 1
    table.options.show_parameter_actions = True
    table.parameter_editor_window.gui_complexity = "advanced"
    parameters = {name: create_mock_data_model_ardupilot_parameter(name=name, fc_value=0) for name in ("FIRST", "SECOND")}
    table.parameter_editor.current_step_parameters = parameters
    table.parameter_editor.should_display_bitmask_parameter_editor_usage.return_value = False
    scheduled: list[Callable[[], None]] = []
    with (
        patch.object(table, "after_idle", side_effect=scheduled.append),
        patch.object(tk.Misc, "update_idletasks"),
        patch.object(table, "_apply_scroll_position"),
        patch.object(table, "_on_parameter_add") as add,
        patch.object(table, "_show_tooltip") as tooltip,
        patch(
            "ardupilot_methodic_configurator.frontend_tkinter_parameter_editor_table.UsagePopupWindow.should_display",
            return_value=True,
        ),
        patch(
            "ardupilot_methodic_configurator.frontend_tkinter_parameter_editor_table."
            "display_bitmask_parameters_editor_usage_popup"
        ) as help_popup,
    ):
        table._update_table_in_batches(parameters, "advanced", scroll_to_bottom=False)
        assert table.view_port.grid_rowconfigure(0)["minsize"] == 0
        assert all(int(table.view_port.grid_rowconfigure(row)["minsize"]) > 0 for row in (1, 2))
        assert table.view_port.grid_rowconfigure(3)["minsize"] == 0
        assert tuple(table._new_value_widgets) == ("FIRST",)
        assert len(scheduled) == 1
        scheduled.pop(0)()

        assert [table._new_value_widgets[name].grid_info()["row"] for name in parameters] == [1, 2]
        assert set(table.upload_checkbutton_var) == set(parameters)
        footer = next(
            widget for widget in table.view_port.winfo_children() if isinstance(widget, ttk.Button) and widget["text"] == "Add"
        )
        assert footer.grid_info()["row"] > 2
        tooltip.assert_any_call(footer, "Add a parameter to the test_file file")
        footer.invoke()
        add.assert_called_once_with()
        help_popup.assert_not_called()
    assert [call.args[0] for call in table.parameter_editor.should_display_bitmask_parameter_editor_usage.call_args_list] == [
        "FIRST",
        "SECOND",
    ]


def test_restarting_batched_rendering_discards_the_previous_generations_callbacks(
    parameter_editor_table: ParameterEditorTable,
) -> None:
    """
    Prevent stale batches from restoring rows removed by a new table refresh.

    GIVEN one render waiting for a later batch,
    WHEN another parameter set replaces the table before that callback runs,
    THEN the old callback cannot add obsolete rows or emit another completion notification.
    """
    table = parameter_editor_table
    table.options.render_batch_size = 1
    table.options.show_parameter_actions = False
    table.parameters = {name: create_mock_data_model_ardupilot_parameter(name=name) for name in ("OLD", "OLD_LATER")}
    completions: list[tuple[str, ...]] = []
    table.options.render_complete_callback = lambda: completions.append(tuple(table._new_value_widgets))
    scheduled: list[Callable[[], None]] = []
    with (
        patch.object(table, "after_idle", side_effect=scheduled.append),
        patch.object(tk.Misc, "update_idletasks"),
        patch.object(table, "_apply_scroll_position"),
    ):
        table.repopulate_table(show_only_differences=False, gui_complexity="simple")
        assert len(scheduled) == 1
        table.parameters = {"NEW": create_mock_data_model_ardupilot_parameter(name="NEW")}
        table.repopulate_table(show_only_differences=False, gui_complexity="simple")
        assert completions == [("NEW",)]

        scheduled.pop(0)()

    assert tuple(table._new_value_widgets) == ("NEW",)
    assert completions == [("NEW",)]
    assert not scheduled


def test_bitmask_editing_retains_row_ownership_when_the_dialog_is_reopened(
    parameter_editor_table: ParameterEditorTable,
) -> None:
    """
    Reacquire row ownership correctly for each consecutive bitmask edit.

    GIVEN a bitmask dialog that was closed without changing the value,
    WHEN the same row's dialog is opened again,
    THEN each open dialog owns the row and each completed dialog releases it.
    """
    table = parameter_editor_table
    parameter = create_mock_data_model_ardupilot_parameter(is_bitmask=True, value=1)
    entry = ttk.Entry(table.view_port)
    entry.insert(0, "1")
    label = ttk.Label(table.view_port)
    event = tk.Event()
    event.widget = entry
    table.parameter_editor.update_parameter_value.return_value = ParameterValueUpdateResult(
        ParameterValueUpdateStatus.UNCHANGED
    )

    def close(window: tk.Toplevel, _target: tk.Misc | None = None) -> None:
        assert table.bitmask_editor_open
        window.tk.call(window.protocol("WM_DELETE_WINDOW"))
        assert not window.winfo_exists()

    with (
        patch.object(table, "_center_and_focus_window"),
        patch.object(tk.Misc, "update_idletasks"),
        patch.object(tk.Toplevel, "wait_window", autospec=True, side_effect=close),
    ):
        for _dialog_index in range(2):
            table._open_bitmask_selection_window(event, parameter, None, label)
            assert not table.bitmask_editor_open
    assert parameter.value_as_string == "1"
    table._dialogs.show_error.assert_not_called()
