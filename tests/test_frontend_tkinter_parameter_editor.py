#!/usr/bin/env python3

"""
Behaviour-driven tests for the parameter editor window.

Many fixtures are configured in the tests/conftest.py file.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2024-2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

from __future__ import annotations

import re
import threading
import tkinter as tk
from contextlib import contextmanager, nullcontext
from copy import deepcopy
from functools import partial
from sys import platform as sys_platform
from threading import Event, get_ident
from time import monotonic
from tkinter import font as tkfont
from tkinter import ttk
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast
from unittest.mock import ANY, MagicMock, patch
from unittest.mock import call as mock_call

import pytest

import ardupilot_methodic_configurator.frontend_tkinter_parameter_editor as parameter_editor_module
from ardupilot_methodic_configurator.backend_filesystem import Par
from ardupilot_methodic_configurator.backend_flightcontroller_reconnect import FlightControllerReconnect
from ardupilot_methodic_configurator.data_model_ardupilot_parameter import ArduPilotParameter
from ardupilot_methodic_configurator.data_model_mcp_dto import McpRequestError
from ardupilot_methodic_configurator.data_model_mcp_services import AmcMcpServices, ValueChange
from ardupilot_methodic_configurator.data_model_mcp_tool_policy import TOOLS
from ardupilot_methodic_configurator.data_model_par_dict import ParDict
from ardupilot_methodic_configurator.data_model_parameter_editor import (
    LogAnalysisInputs,
    ParameterEditor,
    ParameterValueUpdateResult,
    ParameterValueUpdateStatus,
)
from ardupilot_methodic_configurator.data_model_upload_selection import UploadSelection
from ardupilot_methodic_configurator.data_model_vehicle_components import ComponentDataModel
from ardupilot_methodic_configurator.data_model_vehicle_components_json_schema import VehicleComponentsJsonSchema
from ardupilot_methodic_configurator.frontend_tkinter_base_window import BaseWindow
from ardupilot_methodic_configurator.frontend_tkinter_component_editor import ComponentEditorWindow
from ardupilot_methodic_configurator.frontend_tkinter_connection_recovery import (
    ConnectionRecovery,
    RecoveryCallbacks,
    RecoveryState,
)
from ardupilot_methodic_configurator.frontend_tkinter_mcp_bridge import EditorSession, Request
from ardupilot_methodic_configurator.frontend_tkinter_navigation_lock import NavigationLock
from ardupilot_methodic_configurator.frontend_tkinter_parameter_editor import (
    ParameterEditorAction,
    ParameterEditorUiServices,
    ParameterEditorWindow,
)
from ardupilot_methodic_configurator.frontend_tkinter_parameter_editor_table import ParameterEditorTable
from ardupilot_methodic_configurator.frontend_tkinter_scroll_frame import ScrollFrame
from ardupilot_methodic_configurator.frontend_tkinter_show import MonitorBounds
from ardupilot_methodic_configurator.frontend_tkinter_stage_progress import StageProgressBar
from ardupilot_methodic_configurator.log_analysis.data_model_log_data import LogData
from ardupilot_methodic_configurator.plugins.data_model_accelerometer_calibration import AccelerometerCalibrationDataModel
from ardupilot_methodic_configurator.plugins.data_model_ahrs_orientation import AhrsOrientationDataModel
from ardupilot_methodic_configurator.plugins.data_model_autotune_gain_backoff import AutotuneGainBackoffDataModel
from ardupilot_methodic_configurator.plugins.frontend_tkinter_accelerometer_calibration import AccelerometerCalibrationView
from ardupilot_methodic_configurator.plugins.frontend_tkinter_ahrs_orientation import AhrsOrientationView
from ardupilot_methodic_configurator.plugins.frontend_tkinter_autotune_gain_backoff import AutotuneGainBackoffView
from ardupilot_methodic_configurator.plugins.plugin_constants import (
    PLUGIN_AHRS_ORIENTATION,
    PLUGIN_AUTOTUNE_GAIN_BACKOFF,
    PLUGIN_RC_CALIBRATION,
)
from ardupilot_methodic_configurator.plugins.plugin_factory import PluginFactory
from ardupilot_methodic_configurator.plugins.plugin_protocol import PluginPauseReason

if TYPE_CHECKING:
    from collections.abc import Callable, Generator, Iterator, Sequence
    from pathlib import Path

    from ardupilot_methodic_configurator.backend_filesystem import LocalFilesystem
    from ardupilot_methodic_configurator.plugins.plugin_protocol import PluginView

# pylint: disable=too-many-lines, redefined-outer-name, protected-access

# ============================== SHARED FIXTURES ==============================


@pytest.mark.parametrize("report_exists", [False, True])
def test_tuning_graph_button_reflects_tuning_report_availability(
    root: tk.Tk, parameter_editor: MagicMock, tmp_path: Path, report_exists: bool
) -> None:
    """The tuning graph button is enabled only when tuning_report.csv exists."""
    editor = _create_editor(parameter_editor)
    editor.root = root
    parameter_editor.get_vehicle_directory.return_value = str(tmp_path)
    parameter_editor.parameter_files.return_value = ["01_initial.param"]
    if report_exists:
        (tmp_path / "tuning_report.csv").write_text("param,00_default.param\n", encoding="utf-8")
    parent = ttk.Frame(root)
    try:
        with (
            patch.object(editor, "put_image_in_label", return_value=ttk.Label(parent)),
            patch.object(parameter_editor_module, "show_tooltip"),
            patch.object(editor, "on_open_tuning_graph_click") as open_graph,
        ):
            editor._create_logo_and_forum_help_widgets(parent, "test", "TButton")
            buttons = [w for child in parent.winfo_children() for w in child.winfo_children() if isinstance(w, ttk.Button)]
            graph = next(btn for btn in buttons if btn.cget("text") == "Tuning Parameter Graph")
            assert graph.instate(("!disabled",)) == report_exists
            graph.invoke()
            assert open_graph.call_count == int(report_exists)
    finally:
        parent.destroy()


def test_tuning_graph_error_is_shown(parameter_editor: MagicMock, tmp_path: Path) -> None:
    """A malformed tuning report produces a user-facing error."""
    editor = _create_editor(parameter_editor)
    parameter_editor.get_vehicle_directory.return_value = str(tmp_path)
    with patch.object(parameter_editor_module, "TuningReportWindow", side_effect=ValueError("bad csv")):
        editor.on_open_tuning_graph_click()
    editor.ui.show_error.assert_called_once_with("Tuning Graph Error", "bad csv")


def test_tuning_graph_button_becomes_available_after_upload_creates_report(
    root: tk.Tk, parameter_editor: MagicMock, tmp_path: Path
) -> None:
    """
    The tuning graph becomes available during the current session after an upload creates its report.

    GIVEN: the parameter editor starts before tuning_report.csv exists
    WHEN: a successful upload creates the report
    THEN: the tuning graph button is enabled without reopening the editor
    """
    editor = _create_editor(parameter_editor)
    editor.root = root
    parameter_editor.get_vehicle_directory.return_value = str(tmp_path)
    parameter_editor.parameter_files.return_value = ["01_initial.param"]
    parent = ttk.Frame(root)

    def create_report(*_args, **_kwargs) -> bool:
        (tmp_path / "tuning_report.csv").write_text("param,00_default.param\n", encoding="utf-8")
        return True

    try:
        with (
            patch.object(editor, "put_image_in_label", return_value=ttk.Label(parent)),
            patch.object(parameter_editor_module, "show_tooltip"),
            patch.object(editor.ui, "upload_params_with_progress", side_effect=create_report),
        ):
            editor._create_logo_and_forum_help_widgets(parent, "test", "TButton")
            assert editor.tuning_graph_button is not None
            assert editor.tuning_graph_button.instate(("disabled",))

            assert editor.upload_selected_params({})
            assert editor.tuning_graph_button.instate(("!disabled",))
    finally:
        parent.destroy()


def test_analysis_menu_keyboard_activation_focuses_first_action(parameter_editor: MagicMock, tmp_path: Path) -> None:
    """Activating the menu moves focus into it and pointer departure cannot close it while focused."""
    editor = _create_editor(parameter_editor)
    editor._analysis_menu = None
    editor._analysis_menu_hide_job = None
    parameter_editor.get_vehicle_directory.return_value = str(tmp_path)
    trigger = MagicMock()
    trigger.cget.return_value = "normal"
    trigger.winfo_rootx.return_value = trigger.winfo_rooty.return_value = trigger.winfo_height.return_value = 0
    editor.root.winfo_rootx.return_value = editor.root.winfo_rooty.return_value = 0
    menu = MagicMock()
    buttons = [MagicMock() for _ in range(3)]
    menu.winfo_children.return_value = buttons
    editor.root.focus_get.return_value = buttons[0]
    with (
        patch.object(parameter_editor_module.ttk, "Frame", return_value=menu),
        patch.object(parameter_editor_module.ttk, "Button", side_effect=buttons),
        patch.object(parameter_editor_module, "show_tooltip"),
    ):
        editor._show_analysis_menu(trigger, "TButton", focus=True)
        buttons[0].focus_set.assert_called_once()
        editor._hide_analysis_menu_if_outside(trigger)
        menu.destroy.assert_not_called()


def test_analysis_menu_toggles_and_closes_on_outside_click(root: tk.Tk, parameter_editor: MagicMock) -> None:
    """Clicking the trigger toggles the menu, and clicking outside dismisses it."""
    editor = _create_editor(parameter_editor)
    editor.root = root
    editor._analysis_menu = None
    editor._analysis_menu_hide_job = None
    editor._analysis_menu_click_bind_id = None
    editor._analysis_menu_escape_bind_id = None
    trigger = ttk.Button(root, text="Analyse a .bin log")
    outside = ttk.Label(root, text="Outside")
    try:
        with patch.object(parameter_editor_module, "show_tooltip"):
            editor._toggle_analysis_menu(trigger, "TButton")
            assert editor._analysis_menu is not None

            inside_event = tk.Event()
            inside_event.widget = editor._analysis_menu
            editor._on_click_outside_analysis_menu(inside_event, trigger)
            assert editor._analysis_menu is not None

            outside_event = tk.Event()
            outside_event.widget = outside
            editor._on_click_outside_analysis_menu(outside_event, trigger)
            assert editor._analysis_menu is None

            editor._toggle_analysis_menu(trigger, "TButton")
            assert editor._analysis_menu is not None
            assert editor._analysis_menu_escape_bind_id is not None
            with patch.object(trigger, "focus_set") as restore_focus:
                root.tk.call(editor._analysis_menu_escape_bind_id)
                restore_focus.assert_called_once_with()
            assert editor._analysis_menu is None

            editor._toggle_analysis_menu(trigger, "TButton")
            assert editor._analysis_menu is not None
            editor._toggle_analysis_menu(trigger, "TButton")
            assert editor._analysis_menu is None
    finally:
        editor._close_analysis_menu()
        trigger.destroy()
        outside.destroy()


def _wait_for_layout(window: tk.Toplevel, ready: Callable[[], bool]) -> None:
    """Let Windows deliver geometry events, with a deadline so broken layouts still fail."""
    completed = tk.BooleanVar(master=window, value=False)
    poll_job: str | None = None

    def check() -> None:
        nonlocal poll_job
        if ready():
            completed.set(True)
        else:
            poll_job = window.after(10, check)

    timeout_job = window.after(2000, lambda: completed.set(False))
    # Always service the event queue before sampling newly mapped child geometry.
    poll_job = window.after(0, check)
    try:
        window.wait_variable(completed)
        assert completed.get(), "Window geometry did not settle before the layout check"
    finally:
        window.after_cancel(timeout_job)
        if poll_job is not None:
            window.after_cancel(poll_job)


def _set_layout_dpi(root: tk.Tk, dpi: int) -> None:
    """Set DPI before creating widgets and refresh fonts cached by the shared Tk root."""
    root.tk.call("tk", "scaling", dpi / 72)
    for name in tkfont.names(root):
        if name.startswith("Tk"):
            tkfont.nametofont(name, root=root).configure(family="Arial", size=10)


@contextmanager
def _layout_display(root: tk.Tk, dpi: int = 96) -> Generator[tk.Tk, None, None]:
    """Give fixed-pixel scenarios explicit fonts, DPI and theme, without leaking them."""
    original_scaling = float(root.tk.call("tk", "scaling"))
    fonts = {name: tkfont.nametofont(name, root=root) for name in tkfont.names(root) if name.startswith("Tk")}
    original_fonts = {name: font.configure() for name, font in fonts.items()}
    style = ttk.Style(root)
    original_theme = style.theme_use()
    try:
        style.theme_use("alt")
        _set_layout_dpi(root, dpi)
        # These settings are synchronous. Let each layout scenario settle its own
        # widgets instead of draining every idle callback on the shared interpreter.
        yield root
    finally:
        root.tk.call("tk", "scaling", original_scaling)
        for name, font in fonts.items():
            original_font = original_fonts[name]
            assert original_font is not None
            font.configure(**original_font)
        style.theme_use(original_theme)


@pytest.fixture
def layout_root(root: tk.Tk) -> Iterator[tk.Tk]:
    """Match fixed-pixel windows to 96 DPI; individual scenarios may select another DPI."""
    with _layout_display(root) as configured_root:
        yield configured_root


def _configure_root_stubs(root: MagicMock) -> None:
    root.quit = MagicMock()
    root.after = MagicMock()
    root.wait_window = MagicMock()
    root.winfo_rootx = MagicMock(return_value=0)
    root.winfo_rooty = MagicMock(return_value=0)
    root.winfo_width = MagicMock(return_value=800)
    root.winfo_height = MagicMock(return_value=600)
    root.winfo_x = MagicMock(return_value=0)
    root.winfo_y = MagicMock(return_value=0)
    root.geometry = MagicMock(return_value="800x600+0+0")
    root.state = MagicMock(return_value="normal")
    root.attributes = MagicMock(return_value=0)
    root.tk.getboolean.side_effect = lambda value: str(value).lower() in ("1", "true")


def _build_parameter_area_container() -> MagicMock:
    container = MagicMock()
    container.destroy = MagicMock()
    container.pack = MagicMock()
    container.winfo_children = MagicMock(return_value=[])
    container.cget.return_value = 0
    return container


def _configure_layout_stubs(editor: ParameterEditorWindow) -> None:
    """Supply numeric widget dimensions when the widget factory is stubbed out."""
    if not hasattr(editor, "main_frame"):
        editor.main_frame = MagicMock()
    main_frame = cast("MagicMock", editor.main_frame)
    main_frame.winfo_children = MagicMock(return_value=[])
    main_frame.winfo_height = MagicMock(return_value=600)
    editor.parameter_area_container = _build_parameter_area_container()


def _create_editor(parameter_editor: MagicMock) -> ParameterEditorWindow:  # noqa: PLR0915, RUF100 # pylint: disable=too-many-statements
    editor = ParameterEditorWindow.__new__(ParameterEditorWindow)
    editor.navigation_lock = NavigationLock()
    editor._connection_recovery = None
    editor._file_browser_window = None
    editor._log_analysis_running = False
    editor._external_operation_active = False
    editor.parameter_editor = parameter_editor
    editor.root = MagicMock()
    editor.root.tk.call.return_value = ""
    _configure_root_stubs(editor.root)
    editor.dpi_scaling_factor = 1.0
    editor.gui_complexity = "normal"
    editor.stage_progress_bar = MagicMock()
    editor.documentation_frame = MagicMock()
    editor.documentation_frame.get_auto_open_documentation_in_browser.return_value = False
    editor.documentation_frame.refresh_documentation_labels = MagicMock()
    editor.documentation_frame.update_why_why_now_tooltip = MagicMock()
    editor.parameter_editor_table = MagicMock()
    editor.parameter_editor_table.bitmask_editor_open = False
    editor.parameter_editor_table.repopulate = MagicMock()
    editor.parameter_editor_table.get_upload_selected_params = MagicMock(return_value={})
    editor.parameter_editor_table.view_port = MagicMock()
    editor._log_availability_report_window = None
    editor._log_report_return_pending = False
    focus_widget = MagicMock()
    editor.parameter_editor_table.view_port.focus_get.return_value = focus_widget
    progress_windows: list[MagicMock] = []

    def _progress_factory(*_args, **_kwargs) -> MagicMock:  # type: ignore[no-untyped-def]
        progress = MagicMock()
        progress.update_progress_bar = MagicMock()
        progress.update_progress_bar_300_pct = MagicMock()
        progress.destroy = MagicMock()
        progress_windows.append(progress)

        return progress

    editor._test_progress_windows = progress_windows  # type: ignore[attr-defined]
    editor.ui = ParameterEditorUiServices(
        create_progress_window=_progress_factory,
        ask_yesno=MagicMock(return_value=True),
        ask_retry_cancel=MagicMock(return_value=True),
        show_warning=MagicMock(),
        show_error=MagicMock(),
        show_info=MagicMock(),
        asksaveasfilename=MagicMock(return_value=""),
        askopenfilename=MagicMock(return_value=""),
        exit_callback=MagicMock(),
        extract_log_data=MagicMock(return_value=_log_data("ArduPlane", (4, 5, 5))),
        analyze_log_data_callback=MagicMock(),
        load_apm_doc=MagicMock(return_value={"LOG_BITMASK": {"fields": {"Bitmask": "9:Battery Monitor"}}}),
    )
    editor.current_plugin = None
    editor.current_plugin_view = None
    combo = MagicMock()
    combo.get.return_value = "01_initial.param"

    def select_file(filename: str) -> None:
        combo.get.return_value = filename

    combo.set.side_effect = select_file
    combo.__getitem__.return_value = ("01_initial.param",)
    editor.file_selection_combobox = combo
    editor.show_only_differences = MagicMock()
    editor.show_only_differences.get.return_value = False
    editor.annotate_params_into_files = MagicMock()
    editor.annotate_params_into_files.get.return_value = False
    editor.skip_button = MagicMock()
    editor._param_download_progress_window = None
    editor._param_download_progress_window_upload = None
    editor._reset_progress_window = None
    editor.file_upload_progress_window = None
    editor._configured_upload_active = False
    editor._connection_status = MagicMock()
    editor._param_file_change_active = False
    editor._close_after_configured_upload = False
    editor._close_pending = False
    _configure_layout_stubs(editor)
    parameter_area_container = _build_parameter_area_container()
    editor.parameter_area_container = parameter_area_container
    editor.parameter_container = parameter_area_container
    editor.parameter_area_paned = None
    editor.inline_component_editor = None
    editor.inline_component_scroll_frame = None
    editor._inline_component_chrome_height = 0
    editor._parameter_area_resize_pending = False
    editor._parameter_area_resize_running = False
    editor._parameter_area_resize_job = None
    editor._inline_component_name = None
    editor._updating_inline_editor = False
    editor._initialize_editor_session_state()
    editor.inline_component_container = MagicMock()
    editor.inline_component_container.winfo_reqheight.return_value = 74
    editor.inline_component_container.cget.return_value = 0
    return editor


def _log_data(vehicle_type: str = "ArduPlane", firmware_version: tuple[int, int, int] = (4, 5, 5)) -> LogData:
    log_data = LogData()
    log_data.vehicle_type = vehicle_type
    log_data.firmware_version = firmware_version
    return log_data


def _simulate_step_switch(model: MagicMock) -> None:
    """Update the active file when a GUI test switches steps through the model double."""

    def switch_step(filename: str, *_args: object, **_kwargs: object) -> tuple[str, bool]:
        model.current_file = filename
        return filename, True

    model.handle_param_file_change_workflow.side_effect = switch_step


@pytest.fixture
def parameter_editor() -> MagicMock:
    """Provide a realistic parameter editor data model double."""
    manager = MagicMock()
    manager.current_file = "00_previous.param"
    manager.configuration_phases.return_value = True
    manager.handle_param_file_change_workflow.return_value = ("01_initial.param", True)
    manager.get_plugin.return_value = None
    manager.get_current_component.return_value = None
    manager.update_vehicle_components.return_value = True
    manager.preview_connection_change.return_value = None
    manager.rebuild_current_step_parameters.return_value = ([], [])
    manager.handle_copy_fc_values_workflow = MagicMock(return_value="close")
    manager.open_documentation_in_browser = MagicMock()

    def _download_fc_parameters(
        get_progress_callback: Callable | None = None, *, response_timeout: float | None = None
    ) -> None:
        assert response_timeout is None
        if get_progress_callback is not None:
            callback = get_progress_callback()
            if callback is not None:
                callback(50, 100)

    manager.download_flight_controller_parameters = MagicMock(side_effect=_download_fc_parameters)
    manager.upload_selection = UploadSelection()
    manager.upload_selected_params_workflow = MagicMock()
    manager.write_summary_files_workflow = MagicMock()
    manager.last_upload_progress_callback = None
    manager.get_log_analysis_context_inputs = MagicMock(
        return_value=LogAnalysisInputs(
            project_vehicle_type="ArduPlane",
            project_firmware_version="4.5.5",
            vehicle_components={},
            configuration_steps={"project_step.param": {}},
            apm_doc={"LOG_BITMASK": {"fields": {"Bitmask": "9:Battery Monitor"}}},
        )
    )

    def _should_upload_file_to_fc(
        _selected_file: str,
        *,
        get_progress_callback: Callable[[], Callable | None] | None = None,
        **_ignored: object,
    ) -> bool:
        if get_progress_callback is not None:
            manager.last_upload_progress_callback = get_progress_callback()
            if manager.last_upload_progress_callback is not None:
                manager.last_upload_progress_callback(10, 20)
        return True

    manager.should_upload_file_to_fc_workflow = MagicMock(side_effect=_should_upload_file_to_fc)
    manager._should_download_file_from_url_workflow = MagicMock()
    manager.handle_imu_temperature_calibration_workflow = MagicMock()
    manager._handle_file_jump_workflow = MagicMock()
    manager.get_non_default_params = MagicMock(return_value={})
    manager.is_fc_connected = True
    manager.supports_fc_parameter_presence_check = True
    manager.get_nonexistent_fc_parameters.return_value = set()
    manager.rebuild_current_step_parameters.return_value = ([], [])
    manager.get_fc_parameter_presence_candidates.side_effect = lambda: {
        name for name, parameter in manager.current_step_parameters.items() if not parameter.has_fc_value
    }
    manager.is_configuration_step_optional.return_value = False
    manager.get_next_non_optional_file.return_value = None
    manager.get_previous_non_optional_file.return_value = None
    manager.fc_parameters = {"ROLL_P": 0.12}
    return manager


class _DummyTkRoot:  # pylint: disable=too-many-instance-attributes, too-few-public-methods
    """Minimal Tk root stand-in that tracks method calls like a MagicMock."""

    def __init__(self, *args: object, **kwargs: object) -> None:  # pylint: disable=unused-argument
        self.tk = MagicMock()
        self.tk.call = MagicMock(return_value=1.0)
        self._last_child_ids: dict[str, int] | None = {}
        self.children: dict[str, object] = {}
        self._w = "."
        self.title = MagicMock()
        self.geometry = MagicMock()
        self.geometry.return_value = "990x630+0+0"
        self.state = MagicMock(return_value="normal")
        self.attributes = MagicMock(return_value=0)
        self.tk.getboolean.side_effect = lambda value: str(value).lower() in ("1", "true")
        self.protocol = MagicMock()
        self.withdraw = MagicMock()
        self.destroy = MagicMock()
        self.deiconify = MagicMock()
        self.update_idletasks = MagicMock()
        self.after = MagicMock()
        self.after_idle = MagicMock()
        self.winfo_fpixels = MagicMock(return_value=96.0)
        self.winfo_reqheight = MagicMock(return_value=630)
        self.winfo_width = MagicMock(return_value=1)
        self.winfo_height = MagicMock(return_value=1)
        self.winfo_reqwidth = MagicMock(return_value=990)
        self.winfo_pointerx = MagicMock(return_value=0)
        self.winfo_pointery = MagicMock(return_value=0)
        self.winfo_screenwidth = MagicMock(return_value=1920)
        self.winfo_screenheight = MagicMock(return_value=1080)
        self.winfo_rootx = MagicMock(return_value=0)
        self.winfo_rooty = MagicMock(return_value=0)
        self.winfo_x = MagicMock(return_value=0)
        self.winfo_y = MagicMock(return_value=0)
        self.update = MagicMock()
        self.bind = MagicMock()


@pytest.fixture(autouse=True)
def monitor_bounds() -> Iterator[MagicMock]:
    """Keep monitor detection independent of the host display and mocked Tk handles."""
    with patch.object(parameter_editor_module, "get_monitor_bounds", return_value=MonitorBounds(0, 0, 1920, 1080)) as bounds:
        yield bounds


@pytest.fixture(name="_synchronous_mock_editor")
def synchronous_mock_editor(monkeypatch: pytest.MonkeyPatch) -> None:
    """Use synchronous workflows for editors with mocked roots; worker tests opt in."""
    monkeypatch.setattr(parameter_editor_module, "is_macos_sequoia_or_older", lambda: False)


@pytest.fixture
def parameter_editor_window(parameter_editor: MagicMock, _synchronous_mock_editor: None) -> ParameterEditorWindow:
    """Create a headless parameter editor instance."""
    return _create_editor(parameter_editor)


class _FakeEventQueue:
    """Hold the callbacks given to after() until run(), like a Tk event loop that is busy."""

    def __init__(self) -> None:
        self._queue: list[tuple[Callable[..., object], tuple[object, ...]]] = []

    def after(self, _delay_ms: int, callback: Callable[..., object], *args: object) -> None:
        self._queue.append((callback, args))

    def update(self) -> None:
        msg = "update() must not be called: it would handle the queued clicks"
        raise AssertionError(msg)

    def run(self) -> None:
        while self._queue:
            callback, args = self._queue.pop(0)
            callback(*args)


@pytest.mark.parametrize("uses_controller", [False, True])
def test_motor_test_keeps_emergency_keys_and_rejects_external_operations(
    parameter_editor_window: ParameterEditorWindow, *, uses_controller: bool
) -> None:
    window = parameter_editor_window
    window.current_plugin = {"name": "motor_test", "placement": "left"}
    window._log_analysis_running = False
    window._file_browser_window = None
    with (
        patch.object(window.root.tk, "call", return_value=""),
        patch.object(window, "_pause_plugin_receiver") as pause,
        window.reserve_operation(uses_controller=uses_controller) as acquired,
    ):
        assert not acquired
        assert not window.navigation_lock.locked
        pause.assert_not_called()


def test_motor_test_keeps_emergency_keys_during_editor_requests(parameter_editor_window: ParameterEditorWindow) -> None:
    """An assistant cannot navigate away from active motor controls."""
    window = parameter_editor_window
    window.current_plugin = {"name": "motor_test", "placement": "left"}
    session = EditorSession(window)
    tool = next(entry for entry in TOOLS if entry.name == "amc_navigate")
    args = {"editor_session_id": session.session_id, "expected_step": window.parameter_editor.current_file, "target": "next"}
    with pytest.raises(McpRequestError) as error:
        session.dispatch(Request(tool, args, monotonic() + 10, MagicMock()))
    assert error.value.code == "BUSY"
    assert not window.navigation_lock.locked


@pytest.mark.parametrize("uses_controller", [False, True])
def test_control_surface_setup_keeps_pending_edits_during_external_operations(
    parameter_editor_window: ParameterEditorWindow, *, uses_controller: bool
) -> None:
    """
    Preserve endpoint edits until the user confirms them.

    GIVEN: The control-surface step is open
    WHEN: An MCP tool requests the project
    THEN: Controller tools are busy while log analysis leaves the receiver alone
    """
    window = parameter_editor_window
    window.current_plugin = {"name": "control_surface_setup", "placement": "left"}
    window._log_analysis_running = False
    window._file_browser_window = None
    with (
        patch.object(window.root.tk, "call", return_value=""),
        patch.object(window, "_pause_plugin_receiver") as pause,
        window.reserve_operation(uses_controller=uses_controller) as acquired,
    ):
        assert acquired is not uses_controller
        pause.assert_not_called()


@pytest.mark.parametrize("uses_controller", [False, True])
def test_external_reservation_releases_navigation_and_plugins_after_failure(
    parameter_editor_window: ParameterEditorWindow, *, uses_controller: bool
) -> None:
    window = parameter_editor_window
    window._log_analysis_running = False
    window._file_browser_window = None
    resume = MagicMock()
    unlock = MagicMock()

    def fail_while_reserved() -> None:
        with window.reserve_operation(uses_controller=uses_controller) as acquired:
            assert acquired
            assert window.navigation_lock.locked
            assert window._log_analysis_running is (not uses_controller)
            with window.reserve_operation(uses_controller=True) as nested:
                assert not nested
            message = "operation failed"
            raise RuntimeError(message)

    with (
        patch.object(window.root.tk, "call", return_value=""),
        patch.object(window, "_pause_plugin_receiver", return_value=resume),
        patch.object(window, "_lock_connection_plugin", return_value=unlock),
        pytest.raises(RuntimeError, match="operation failed"),
    ):
        fail_while_reserved()
    assert not window.navigation_lock.locked
    assert not window._log_analysis_running
    assert not window._external_operation_active
    assert resume.call_count == unlock.call_count == int(uses_controller)


@pytest.mark.parametrize("upload_button", ["on_upload_selected_click", "on_upload_selected_and_stay_click"])
def test_mcp_cannot_change_upload_flags_during_save_prompt(
    parameter_editor_window: ParameterEditorWindow, upload_button: str
) -> None:
    """A queued edit during the upload prompt must leave the user's selection intact."""
    window = parameter_editor_window
    session = EditorSession(window, "session")
    model, _controller, _filesystem = _install_real_step_model(window, {"GAIN": 2.0}, {"GAIN": 1.0})
    arguments = {"expected_step": model.current_file, "editor_session_id": "session", "flags": {"GAIN": False}}

    def try_edit() -> None:
        request = Request(
            next(tool for tool in TOOLS if tool.name == "amc_set_upload_flags"), arguments, monotonic() + 10, MagicMock()
        )
        with pytest.raises(McpRequestError) as error:
            session.dispatch(request)
        assert error.value.result.data["code"] == "BUSY"

    with (
        patch.object(window, "write_changes_to_intermediate_parameter_file", side_effect=try_edit) as save,
        patch.object(model, "ensure_upload_preconditions", return_value=True),
        patch.object(window, "upload_selected_params", return_value=False),
    ):
        getattr(window, upload_button)()
    save.assert_called_once()
    assert model.upload_selection.get("GAIN", model.current_step_parameters["GAIN"], fc_connected=True)
    assert not window.editor_workflow_active


@pytest.mark.parametrize("dialog", ["bitmask", "native"])
def test_mcp_rejects_value_edits_while_dialog_is_open(parameter_editor_window: ParameterEditorWindow, dialog: str) -> None:
    """A dialog protects the displayed value until the user finishes editing."""
    window = parameter_editor_window
    session = EditorSession(window, "session")
    model, _controller, _filesystem = _install_real_step_model(window, {"GAIN": 2.0}, {"GAIN": 1.0})
    arguments = {
        "expected_step": model.current_file,
        "editor_session_id": "session",
        "changes": [ValueChange(name="GAIN", value=4.0)],
    }
    table = cast("MagicMock", window.parameter_editor_table)
    table.canvas.yview.return_value = (0, 1)
    table.bitmask_editor_open = dialog == "bitmask"
    tk_call = cast("MagicMock", window.root.tk.call)
    tk_call.return_value = ".__tk__messagebox" if dialog == "native" else ""
    with pytest.raises(McpRequestError) as error:
        session.dispatch(
            Request(
                next(tool for tool in TOOLS if tool.name == "amc_set_parameter_values"),
                arguments,
                monotonic() + 10,
                MagicMock(),
            )
        )
    assert error.value.result.data["code"] == "BUSY"
    assert model.current_step_parameters["GAIN"].get_new_value() == 2.0

    table.bitmask_editor_open = False
    tk_call.return_value = ""
    session.dispatch(
        Request(
            next(tool for tool in TOOLS if tool.name == "amc_set_parameter_values"), arguments, monotonic() + 10, MagicMock()
        )
    )
    assert model.current_step_parameters["GAIN"].get_new_value() == 4.0


@pytest.mark.parametrize("action", ["on_previous_click", "on_skip_click", "close_connection_and_quit"])
def test_mcp_cannot_edit_values_during_save_prompt(parameter_editor_window: ParameterEditorWindow, action: str) -> None:
    """Only the value reviewed before the save prompt may be written."""
    window = parameter_editor_window
    session = EditorSession(window, "session")
    model, _controller, _filesystem = _install_real_step_model(window, {"GAIN": 2.0}, {"GAIN": 1.0})
    model.update_parameter_value("GAIN", "3")

    def try_edit(_title: str, _message: str) -> bool:
        arguments = {
            "expected_step": model.current_file,
            "editor_session_id": "session",
            "changes": [ValueChange(name="GAIN", value=4.0)],
        }
        with pytest.raises(McpRequestError) as error:
            session.dispatch(
                Request(
                    next(tool for tool in TOOLS if tool.name == "amc_set_parameter_values"),
                    arguments,
                    monotonic() + 10,
                    MagicMock(),
                )
            )
        assert error.value.result.data["code"] == "BUSY"
        return True

    with (
        patch.object(window.ui, "ask_yesno", side_effect=try_edit) as prompt,
        patch.object(model, "get_previous_non_optional_file", return_value="00_previous.param"),
        patch.object(model, "get_next_non_optional_file", return_value="02_next.param"),
        patch.object(model, "handle_param_file_change_workflow", return_value=(model.current_file, True)),
        patch.object(window, "_present_step_change"),
        patch.object(model, "_has_component_unsaved_changes", return_value=False),
        patch.object(model, "_export_current_file") as save,
    ):
        getattr(window, action)()
    prompt.assert_called_once()
    save.assert_called_once()
    assert model.current_step_parameters["GAIN"].get_new_value() == 3.0
    assert not window.editor_workflow_active


def test_close_reports_wait_for_mcp_log_analysis(parameter_editor_window: ParameterEditorWindow) -> None:
    """Closing explains the delay and finishes once the log worker releases the editor."""
    window = parameter_editor_window
    with patch.object(window, "_commit_focused_edit_and_offer_save") as save:
        with window.reserve_operation(uses_controller=False) as acquired:
            assert acquired
            window.close_connection_and_quit()
            status = cast("MagicMock", window._connection_status)
            status.configure.assert_called_once_with(text="Closing… Waiting for the MCP operation to finish.")
            status.pack.assert_called_once()
            window.root.quit.assert_not_called()
            save.assert_not_called()
        window.root.after.call_args.args[1]()
        save.assert_called_once()
        window.root.quit.assert_called_once()


@pytest.mark.parametrize("deferred", [False, True], ids=["immediate", "after-presence-check"])
def test_mcp_navigation_keeps_the_last_step_open_when_no_differences_remain(
    parameter_editor_window: ParameterEditorWindow, parameter_editor: MagicMock, deferred: bool
) -> None:
    """Navigating to an all-equal final step must not trigger the summary and close workflow."""
    window = parameter_editor_window
    session = EditorSession(window, "session")
    destination = "01_initial.param"
    arguments = {"expected_step": parameter_editor.current_file, "editor_session_id": "session", "target": "next"}
    request = Request(next(tool for tool in TOOLS if tool.name == "amc_navigate"), arguments, monotonic() + 10, MagicMock())
    parameter_editor.get_next_non_optional_file.return_value = destination
    parameter_editor.get_fc_parameter_presence_candidates.side_effect = None
    parameter_editor.get_fc_parameter_presence_candidates.return_value = {"ABSENT"} if deferred else set()
    parameter_editor.get_instructions_popup.return_value = None
    cast("MagicMock", window.show_only_differences).get.return_value = True
    table = cast("MagicMock", window.parameter_editor_table)
    table.options.skip_when_no_differences = True

    def render(show_only_differences: bool, _complexity: str) -> None:
        assert show_only_differences
        assert not table.options.skip_when_no_differences

    table.repopulate_table.side_effect = render
    _simulate_step_switch(parameter_editor)
    with (
        patch.object(AmcMcpServices, "amc_get_current_step", return_value={}),
        patch.object(window, "_update_plugin_layout"),
        patch.object(window, "_update_inline_component_editor"),
        patch.object(window, "_update_skip_button_state"),
        patch.object(window, "_update_previous_button_state"),
    ):
        assert session.dispatch(request).data["current_step"] == destination
        if deferred:
            table.repopulate_table.assert_not_called()
            _complete_presence_probe(window)

    table.repopulate_table.assert_called()
    assert table.options.skip_when_no_differences
    parameter_editor.handle_write_changes_workflow.assert_called_once()
    parameter_editor.write_summary_files_workflow.assert_not_called()


def test_closing_waits_for_mcp_to_release_the_controller(parameter_editor_window: ParameterEditorWindow) -> None:
    """
    Keep the plugin active while an MCP worker owns the controller.

    GIVEN: An MCP operation has paused the plugin and is using the controller.
    WHEN: The user closes the editor during the operation's Tk wait loop.
    THEN: Saving, plugin deactivation and quitting happen once, after the operation ends.
    """
    window = parameter_editor_window
    plugin = MagicMock()
    window.current_plugin_view = plugin

    with patch.object(window, "_commit_focused_edit_and_offer_save") as save:
        with window.reserve_operation(uses_controller=True) as acquired:
            assert acquired
            window.close_connection_and_quit()
            window.close_connection_and_quit()

            save.assert_not_called()
            plugin.on_deactivate.assert_not_called()
            window.root.quit.assert_not_called()
            window.root.after.assert_called_once()

            # Tk can also run a scheduled shutdown retry inside the worker's wait loop.
            window.root.after.call_args.args[1]()
            plugin.on_deactivate.assert_not_called()
            window.root.quit.assert_not_called()

        assert not window.navigation_lock.locked
        window.root.after.call_args.args[1]()

    save.assert_called_once_with()
    plugin.on_deactivate.assert_called_once_with()
    window.root.quit.assert_called_once_with()


def _complete_presence_probe(window: ParameterEditorWindow) -> None:
    """Wait for the worker and deliver its completion on the test's UI thread."""
    runner = window._parameter_presence_runner  # pylint: disable=protected-access
    assert runner.thread is not None
    runner.thread.join(timeout=2)
    assert not runner.thread.is_alive()
    runner.poll()


def _install_real_step_model(
    window: ParameterEditorWindow, file_parameters: dict[str, float], fc_parameters: dict[str, float]
) -> tuple[ParameterEditor, MagicMock, MagicMock]:
    """Replace the window's mocked model by a real ParameterEditor holding one loaded step on firmware 4.7."""
    filename = "01_initial.param"
    filesystem = MagicMock()
    filesystem.file_parameters = {filename: ParDict({name: Par(value) for name, value in file_parameters.items()})}
    filesystem.configuration_steps = {}
    filesystem.forced_parameters = {}
    filesystem.derived_parameters = {}
    filesystem.doc_dict = {}
    filesystem.param_default_dict = {}
    filesystem.get_eval_variables.return_value = {}
    filesystem.compute_forced_and_derived_parameters.return_value = ("", "")
    filesystem.get_plugin.return_value = None
    filesystem.get_instructions_popup.return_value = None
    flight_controller = MagicMock()
    flight_controller.info.flight_sw_version = "4.7.0"
    flight_controller.fc_parameters = dict(fc_parameters)
    flight_controller.get_nonexistent_parameters.return_value = set()
    model = ParameterEditor(filename, flight_controller, filesystem)
    model.rebuild_current_step_parameters()
    window.parameter_editor = model
    return model, flight_controller, filesystem


class TestParameterPresenceCheck:
    """Ensure FC presence results update the model before the table is rendered."""

    @pytest.mark.parametrize("choice", [True, False, "close"])
    @pytest.mark.parametrize("hidden_in_snapshot", [False, True])
    def test_copy_decision_and_plugin_use_values_discovered_by_direct_reads(
        self, parameter_editor_window: ParameterEditorWindow, choice: bool | str, hidden_in_snapshot: bool
    ) -> None:
        """
        Complete direct reads before offering to copy FC values and selecting the final plugin.

        GIVEN: A hidden gain is missing from the bulk snapshot on an external-tool step.
        WHEN: A direct read discovers it and the user chooses Yes, No, or Close.
        THEN: Yes copies its live value, No preserves the file value, and Close exits;
              continuing transfers the file before activating the plugin enabled by the gain.
        """
        window = parameter_editor_window
        filename = "01_initial.param"
        filesystem = MagicMock()
        filesystem.file_parameters = {filename: ParDict({"KNOWN_GAIN": Par(1.0), "HIDDEN_GAIN": Par(2.0)})}
        filesystem.compound_params.return_value = (filesystem.file_parameters[filename], filename)
        filesystem.configuration_steps = {}
        filesystem.forced_parameters = {}
        filesystem.derived_parameters = {}
        filesystem.doc_dict = {}
        filesystem.param_default_dict = {}
        filesystem.get_eval_variables.return_value = {}
        filesystem.auto_changed_by.return_value = "Autotune"
        filesystem.get_instructions_popup.return_value = None
        filesystem.get_plugin.return_value = {
            "name": "test_plugin",
            "placement": "left",
            "if": "'HIDDEN_GAIN' in fc_parameters",
        }
        flight_controller = MagicMock()
        flight_controller.info.flight_sw_version = "4.7.0"
        flight_controller.fc_parameters = {"KNOWN_GAIN": 9.0}

        def discover_hidden_value(*_args: object, **_kwargs: object) -> set[str]:
            flight_controller.fc_parameters["HIDDEN_GAIN"] = 7.0
            return set()

        flight_controller.get_nonexistent_parameters.side_effect = discover_hidden_value
        if hidden_in_snapshot:
            flight_controller.fc_parameters["HIDDEN_GAIN"] = 7.0
        model = ParameterEditor(filename, flight_controller, filesystem)
        window.parameter_editor = model
        events: list[str] = []

        def copy_values(selected_file: str) -> bool | str:
            events.append("copy")
            return model.handle_copy_fc_values_workflow(selected_file, MagicMock(return_value=choice), window.ui.show_info)

        def upload_file(_filename: str) -> bool:
            assert not window.navigation_lock.locked
            events.append("transfer")
            return True

        with (
            patch.object(model, "_handle_file_jump_workflow", return_value=filename),
            patch.object(model, "_download_files_for_step"),
            patch.object(window, "write_changes_to_intermediate_parameter_file"),
            patch.object(window, "_do_tempcal_imu"),
            patch.object(window, "_should_upload_file_to_fc", side_effect=upload_file),
            patch.object(window, "_update_inline_component_editor"),
            patch.object(window, "_update_progress_bar_from_file"),
            patch.object(window, "_update_skip_button_state"),
            patch.object(window, "_update_previous_button_state"),
            patch.object(window, "_should_copy_fc_values_to_file", side_effect=copy_values),
            patch.object(
                window, "_update_plugin_layout", side_effect=lambda *_args, **_kwargs: events.append("plugin")
            ) as plugin,
            patch.object(window, "repopulate_parameter_table", side_effect=lambda: events.append("render")),
            patch.object(window, "close_connection_and_quit") as close,
        ):
            window.on_param_file_combobox_change(None, forced=True)
            if not hidden_in_snapshot:
                assert not events
                assert window.navigation_lock.locked
                _complete_presence_probe(window)

        if choice == "close":
            close.assert_called_once_with()
            assert events == ["copy"]
        else:
            close.assert_not_called()
            assert model.get_parameters_as_par_dict()["HIDDEN_GAIN"].value == (7.0 if choice else 2.0)
            plugin.assert_called_once_with({"name": "test_plugin", "placement": "left"}, force_reload=True)
            assert events == ["copy", "transfer", "plugin", "render"]
        assert not window.navigation_lock.locked

    def test_probe_owns_navigation_and_connection_until_results_are_applied(
        self, parameter_editor_window: ParameterEditorWindow
    ) -> None:
        """GIVEN an active probe, WHEN other controls are used, THEN no competing upload or navigation starts."""
        window = parameter_editor_window
        model, flight_controller, _filesystem = _install_real_step_model(window, {"KNOWN": 1.0, "ABSENT": 2.0}, {"KNOWN": 1.0})
        flight_controller.get_nonexistent_parameters.return_value = {"ABSENT"}
        recovery = MagicMock()
        release = recovery.acquire_operation.return_value
        window._connection_recovery = recovery
        resume = MagicMock()
        with (
            patch.object(window, "_pause_plugin_receiver", return_value=resume),
            patch.object(model, "upload_selected_params_workflow") as upload,
            patch.object(model, "handle_write_changes_workflow") as write,
        ):
            assert window._queue_parameter_presence_check()
            assert window.navigation_lock.locked
            window.on_upload_selected_click()
            window.on_skip_click()
            upload.assert_not_called()
            write.assert_not_called()
            release.assert_not_called()
            resume.assert_not_called()
            _complete_presence_probe(window)

        assert not window.navigation_lock.locked
        release.assert_called_once_with()
        resume.assert_called_once_with()
        assert list(model.current_step_parameters) == ["KNOWN"]
        window.parameter_editor_table.repopulate_table.assert_called_once()

    def test_followup_probe_retains_all_previously_confirmed_absences(
        self, parameter_editor_window: ParameterEditorWindow
    ) -> None:
        """GIVEN an absent row and a new N/A row found by the rebuild, WHEN both probes finish, THEN absence is cumulative."""
        window = parameter_editor_window
        model, flight_controller, filesystem = _install_real_step_model(window, {"KNOWN": 1.0, "ABSENT": 2.0}, {"KNOWN": 1.0})
        step_file = model.current_file

        calls: list[list[str]] = []

        def probe(names: list[str], *_args: object, **_kwargs: object) -> set[str]:
            calls.append(list(names))
            if len(calls) == 1:
                filesystem.file_parameters[step_file]["NEW"] = Par(3.0)
                return {"ABSENT"}
            return set()

        flight_controller.get_nonexistent_parameters.side_effect = probe
        assert window._queue_parameter_presence_check()
        _complete_presence_probe(window)
        assert window.navigation_lock.locked
        window.parameter_editor_table.repopulate_table.assert_not_called()
        _complete_presence_probe(window)

        assert calls == [["ABSENT"], ["NEW"]]
        assert sorted(model.current_step_parameters) == ["KNOWN", "NEW"]
        assert not window.navigation_lock.locked
        window.parameter_editor_table.repopulate_table.assert_called_once()

    def test_presence_check_reports_messages_about_the_final_rows(
        self, parameter_editor_window: ParameterEditorWindow
    ) -> None:
        """GIVEN a warning that depends on the read values, WHEN the probe ends, THEN the warning is shown."""
        window = parameter_editor_window
        model, flight_controller, _filesystem = _install_real_step_model(window, {"KNOWN": 1.0, "ROW": 2.0}, {"KNOWN": 1.0})
        flight_controller.get_nonexistent_parameters.return_value = set()
        assert window._queue_parameter_presence_check()

        with patch.object(model, "new_final_row_infos", return_value=[("Title", "Message")]):
            _complete_presence_probe(window)

        window.ui.show_info.assert_called_once_with("Title", "Message")

    def test_recovery_reports_messages_about_the_final_rows(self, parameter_editor_window: ParameterEditorWindow) -> None:
        """GIVEN an absent row that returns, WHEN the connection is recovered, THEN a warning about the new rows is shown."""
        window = parameter_editor_window
        model, flight_controller, _filesystem = _install_real_step_model(window, {"KNOWN": 1.0, "ROW": 2.0}, {"KNOWN": 1.0})
        model.rebuild_current_step_parameters({"ROW"})
        flight_controller.fc_parameters["ROW"] = 2.0
        window._connection_status = MagicMock()

        with patch.object(model, "new_final_row_infos", return_value=[("Title", "Message")]):
            window._finish_connection_recovery()

        assert "ROW" in model.current_step_parameters
        window.ui.show_info.assert_called_once_with("Title", "Message")

    def test_reset_discards_an_old_result_and_rechecks_without_overlapping_receivers(
        self, parameter_editor_window: ParameterEditorWindow
    ) -> None:
        """GIVEN a reset during a probe, WHEN its stale result arrives, THEN it is ignored and the rows are rechecked."""
        window = parameter_editor_window
        model, flight_controller, _filesystem = _install_real_step_model(window, {"KNOWN": 1.0, "ROW": 2.0}, {"KNOWN": 1.0})
        flight_controller.get_nonexistent_parameters.side_effect = [{"ROW"}, set()]
        assert window._queue_parameter_presence_check()
        assert window._queue_parameter_presence_check()
        assert flight_controller.get_nonexistent_parameters.call_count <= 1
        _complete_presence_probe(window)
        assert window.navigation_lock.locked
        assert "ROW" in model.current_step_parameters
        _complete_presence_probe(window)

        assert "ROW" in model.current_step_parameters
        assert [call.args[0] for call in flight_controller.get_nonexistent_parameters.call_args_list] == [["ROW"], ["ROW"]]
        assert not window.navigation_lock.locked

    def test_reset_to_a_step_without_na_rows_releases_the_editor_and_keeps_current_values(
        self, parameter_editor_window: ParameterEditorWindow
    ) -> None:
        """GIVEN a refreshed step, WHEN the old probe ends, THEN nothing is removed and the editor is usable."""
        window = parameter_editor_window
        model, flight_controller, _filesystem = _install_real_step_model(
            window, {"KNOWN": 1.0, "NOW_PRESENT": 2.0}, {"KNOWN": 1.0}
        )
        flight_controller.get_nonexistent_parameters.return_value = {"NOW_PRESENT"}
        assert window._queue_parameter_presence_check()
        flight_controller.fc_parameters["NOW_PRESENT"] = 5.0

        assert window._queue_parameter_presence_check()
        _complete_presence_probe(window)

        assert "NOW_PRESENT" in model.current_step_parameters
        window.parameter_editor_table.repopulate_table.assert_called_once()
        assert not window.navigation_lock.locked

    @pytest.mark.parametrize("failure_stage", ["start", "rebuild"])
    def test_failures_release_navigation_and_the_connection_lease(
        self, parameter_editor_window: ParameterEditorWindow, parameter_editor: MagicMock, failure_stage: str
    ) -> None:
        """GIVEN a worker-start or model error, WHEN probing fails, THEN controls and reception are released."""
        window = parameter_editor_window
        recovery = MagicMock()
        window._connection_recovery = recovery
        parameter_editor.current_step_parameters = {"ABSENT": MagicMock(has_fc_value=False)}
        parameter_editor.rebuild_current_step_parameters.side_effect = RuntimeError("rebuild failed")
        if failure_stage == "start":
            with (
                patch.object(window._parameter_presence_runner, "start", side_effect=RuntimeError("start failed")),
                pytest.raises(RuntimeError, match="start failed"),
            ):
                window._queue_parameter_presence_check()
        else:
            window._queue_parameter_presence_check()
            with pytest.raises(RuntimeError, match="rebuild failed"):
                _complete_presence_probe(window)

        assert not window.navigation_lock.locked
        recovery.acquire_operation.return_value.assert_called_once_with()

    def test_closing_waits_for_the_probe_to_stop_before_quitting(
        self, parameter_editor_window: ParameterEditorWindow, parameter_editor: MagicMock
    ) -> None:
        """GIVEN a running receiver, WHEN closing, THEN cancel it and wait without applying its late result."""
        window = parameter_editor_window
        started, finish = Event(), Event()
        cancellation_seen = []
        parameter_editor.current_step_parameters = {"ABSENT": MagicMock(has_fc_value=False)}

        def probe(_names: list[str], *, cancellation_requested: Callable[[], bool]) -> set[str]:
            started.set()
            assert finish.wait(5)
            cancellation_seen.append(cancellation_requested())
            return {"ABSENT"}

        parameter_editor.get_nonexistent_fc_parameters.side_effect = probe
        with (
            patch.object(window, "_stop_connection_monitor", return_value=True) as stop_monitor,
            patch.object(window, "_commit_focused_edit_and_offer_save") as save,
        ):
            try:
                window._queue_parameter_presence_check()
                assert started.wait(2)
                window.close_connection_and_quit()
                assert window._parameter_presence_cancelled.is_set()
                assert window.navigation_lock.locked
                window.root.quit.assert_not_called()
                stop_monitor.assert_not_called()
            finally:
                finish.set()
                if window._parameter_presence_runner.thread is not None:
                    window._parameter_presence_runner.thread.join(timeout=2)
            window._parameter_presence_runner.poll()
            window._finish_pending_close()

        assert cancellation_seen == [True]
        parameter_editor.rebuild_current_step_parameters.assert_not_called()
        save.assert_called_once_with()
        window.root.quit.assert_called_once_with()
        assert not window.navigation_lock.locked

    @pytest.mark.parametrize("supported_firmware", [False, True])
    def test_step_rendering_waits_for_presence_checks_only_on_supported_firmware(
        self,
        parameter_editor_window: ParameterEditorWindow,
        parameter_editor: MagicMock,
        supported_firmware: bool,
    ) -> None:
        """GIVEN N/A rows, WHEN opening a step, THEN only firmware 4.7+ starts a worker and defers rendering."""
        parameter_editor.supports_fc_parameter_presence_check = supported_firmware
        parameter_editor.current_step_parameters = {"MISSING": MagicMock(has_fc_value=False)}

        parameter_editor_window.on_param_file_combobox_change(None, forced=True)

        if supported_firmware:
            assert parameter_editor_window._parameter_presence_runner.active
            parameter_editor_window.parameter_editor_table.show_parameter_presence_check_in_progress.assert_called_once_with()
            parameter_editor_window.parameter_editor_table.repopulate_table.assert_not_called()
            _complete_presence_probe(parameter_editor_window)
        else:
            assert not parameter_editor_window._parameter_presence_runner.active
            parameter_editor_window.parameter_editor_table.show_parameter_presence_check_in_progress.assert_not_called()
            parameter_editor_window.parameter_editor_table.repopulate_table.assert_called_once_with(
                parameter_editor_window.show_only_differences.get(), "normal"
            )
            parameter_editor.get_nonexistent_fc_parameters.assert_not_called()
            parameter_editor.rebuild_current_step_parameters.assert_not_called()

    def test_absent_parameters_are_removed_from_the_model_before_the_table_renders(
        self, parameter_editor_window: ParameterEditorWindow
    ) -> None:
        """GIVEN a parameter the firmware does not have, WHEN probing completes, THEN the render sees it already removed."""
        window = parameter_editor_window
        model, flight_controller, _filesystem = _install_real_step_model(window, {"KNOWN": 1.0, "ABSENT": 2.0}, {"KNOWN": 1.0})
        flight_controller.get_nonexistent_parameters.return_value = {"ABSENT"}
        rendered_with: list[list[str]] = []
        window.repopulate_parameter_table = MagicMock(  # type: ignore[method-assign]
            side_effect=lambda: rendered_with.append(list(model.current_step_parameters))
        )

        assert window._queue_parameter_presence_check()
        _complete_presence_probe(window)

        assert rendered_with == [["KNOWN"]]

    def test_inconclusive_probe_failure_keeps_rows_visible_and_releases_access(
        self, parameter_editor_window: ParameterEditorWindow
    ) -> None:
        """GIVEN a failed read, WHEN completion arrives, THEN retain the N/A row and unlock the editor."""
        window = parameter_editor_window
        model, flight_controller, _filesystem = _install_real_step_model(
            window, {"KNOWN": 1.0, "UNKNOWN": 2.0}, {"KNOWN": 1.0}
        )
        flight_controller.get_nonexistent_parameters.side_effect = OSError("link lost")
        assert window._queue_parameter_presence_check()
        _complete_presence_probe(window)

        assert "UNKNOWN" in model.current_step_parameters
        assert not window.navigation_lock.locked
        window.parameter_editor_table.repopulate_table.assert_called_once()

    def test_a_new_file_rechecks_names_that_an_earlier_file_already_probed(
        self, parameter_editor_window: ParameterEditorWindow
    ) -> None:
        """GIVEN a finished probe, WHEN another step is opened, THEN its candidates are probed again."""
        window = parameter_editor_window
        _model, flight_controller, _filesystem = _install_real_step_model(
            window, {"KNOWN": 1.0, "ABSENT": 2.0}, {"KNOWN": 1.0}
        )
        flight_controller.get_nonexistent_parameters.return_value = {"ABSENT"}
        assert window._queue_parameter_presence_check()
        _complete_presence_probe(window)
        assert flight_controller.get_nonexistent_parameters.call_count == 1

        assert window._queue_parameter_presence_check()
        _complete_presence_probe(window)

        assert flight_controller.get_nonexistent_parameters.call_count == 2

    def test_a_replaced_batch_cannot_apply_its_result_or_release_the_newer_batch(
        self, parameter_editor_window: ParameterEditorWindow
    ) -> None:
        """GIVEN a newer batch owning the lease, WHEN an older batch completes, THEN it changes nothing."""
        window = parameter_editor_window
        model, flight_controller, _filesystem = _install_real_step_model(window, {"KNOWN": 1.0, "ABSENT": 2.0}, {"KNOWN": 1.0})
        flight_controller.get_nonexistent_parameters.return_value = {"ABSENT"}
        assert window._queue_parameter_presence_check()
        window._parameter_presence_cancelled = Event()

        _complete_presence_probe(window)

        assert "ABSENT" in model.current_step_parameters
        assert window.navigation_lock.locked
        window.parameter_editor_table.repopulate_table.assert_not_called()
        window._release_parameter_presence_access()

    def test_a_result_for_a_file_that_is_no_longer_open_is_not_applied(
        self, parameter_editor_window: ParameterEditorWindow
    ) -> None:
        """GIVEN navigation to another file during a probe, WHEN it completes, THEN its absences are not applied."""
        window = parameter_editor_window
        model, flight_controller, _filesystem = _install_real_step_model(window, {"KNOWN": 1.0, "ABSENT": 2.0}, {"KNOWN": 1.0})

        probes: list[list[str]] = []

        def probe(names: list[str], *_args: object, **_kwargs: object) -> set[str]:
            probes.append(names)
            if len(probes) > 1:
                return set()
            model.current_file = "02_other.param"
            return {"ABSENT"}

        flight_controller.get_nonexistent_parameters.side_effect = probe
        with patch.object(model, "rebuild_current_step_parameters", return_value=([], [])) as rebuild:
            assert window._queue_parameter_presence_check()
            _complete_presence_probe(window)
            _complete_presence_probe(window)

        rebuild.assert_called_once_with(set())
        assert not window.navigation_lock.locked

    def test_closing_while_results_are_applied_skips_the_finishing_steps(
        self, parameter_editor_window: ParameterEditorWindow
    ) -> None:
        """GIVEN a close request during the rebuild, WHEN the probe completes, THEN the step is not finished or rendered."""
        window = parameter_editor_window
        _model, flight_controller, _filesystem = _install_real_step_model(
            window, {"KNOWN": 1.0, "ABSENT": 2.0}, {"KNOWN": 1.0}
        )
        flight_controller.get_nonexistent_parameters.return_value = {"ABSENT"}
        with (
            patch.object(
                window, "_rebuild_step_and_report_new_messages", side_effect=lambda *_: setattr(window, "_close_pending", True)
            ),
            patch.object(window, "_finish_parameter_presence_check") as finish,
        ):
            assert window._queue_parameter_presence_check()
            _complete_presence_probe(window)

        finish.assert_not_called()
        assert not window.navigation_lock.locked

    def test_destroying_the_editor_cancels_probes_but_child_widgets_do_not(
        self, parameter_editor_window: ParameterEditorWindow
    ) -> None:
        """GIVEN <Destroy> events, WHEN a child widget is destroyed, THEN the probe continues; the root stops it."""
        window = parameter_editor_window
        window._close_pending = False
        window._parameter_presence_cancelled = Event()

        window._on_parameter_presence_destroy(SimpleNamespace(widget=MagicMock()))  # type: ignore[arg-type]
        assert not window._close_pending
        assert not window._parameter_presence_cancelled.is_set()

        window._on_parameter_presence_destroy(SimpleNamespace(widget=window.root))  # type: ignore[arg-type]
        assert window._close_pending
        assert window._parameter_presence_cancelled.is_set()

    def test_table_rendering_is_deferred_only_while_the_current_file_is_being_probed(
        self, parameter_editor_window: ParameterEditorWindow, parameter_editor: MagicMock
    ) -> None:
        """GIVEN a probe for a file, WHEN the table is refreshed, THEN only that file's refresh is deferred."""
        window = parameter_editor_window
        parameter_editor.current_file = "01_initial.param"

        window._parameter_presence_file = "01_initial.param"
        window.repopulate_parameter_table()
        window.parameter_editor_table.repopulate_table.assert_not_called()

        window._parameter_presence_file = "02_other.param"
        window.repopulate_parameter_table()
        window.parameter_editor_table.repopulate_table.assert_called_once()

    def test_a_probe_locks_the_inline_component_editor_controls(
        self, parameter_editor_window: ParameterEditorWindow, root: tk.Tk
    ) -> None:
        """GIVEN inline component controls, WHEN a probe owns the connection, THEN they are disabled until it ends."""
        window = parameter_editor_window
        window.current_plugin_view = None
        window.inline_component_container = ttk.Frame(root)
        control = ttk.Button(window.inline_component_container)
        try:
            unlock = window._lock_connection_plugin(object())
            assert control.instate(("disabled",))
            unlock()
            assert not control.instate(("disabled",))
        finally:
            window.inline_component_container.destroy()

    def test_inline_component_controls_are_created_before_the_probe_locks_them(
        self, parameter_editor_window: ParameterEditorWindow, parameter_editor: MagicMock
    ) -> None:
        """GIVEN a step change, WHEN the editor loads it, THEN inline controls exist before the probe locks widgets."""
        window = parameter_editor_window
        order = MagicMock()
        parameter_editor.handle_param_file_change_workflow.return_value = ("01_initial.param", True)
        with (
            patch.object(window, "_update_inline_component_editor", order.inline),
            patch.object(window, "_queue_parameter_presence_check", order.probe),
        ):
            window.on_param_file_combobox_change(None, forced=True)

        assert [call[0] for call in order.mock_calls[:2]] == ["inline", "probe"]


@pytest.fixture
def editor_factory(parameter_editor: MagicMock, _synchronous_mock_editor: None) -> Callable[[], ParameterEditorWindow]:
    """Factory fixture that returns isolated editor instances."""

    def _factory() -> ParameterEditorWindow:
        return _create_editor(parameter_editor)

    return _factory


class TestParameterEditorUiServices:
    """Cover the ParameterEditorUiServices helper container."""

    def test_mismatch_ignores_working_directory_metadata(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.chdir(tmp_path)
        (tmp_path / "apm.pdef.xml").write_text("<wrong-vehicle/>", encoding="utf-8")
        with patch("ardupilot_methodic_configurator.annotate_params.download_parameter_metadata", return_value=False) as fetch:
            ParameterEditorUiServices.default().load_apm_doc(str(tmp_path), "ArduCopter", "4.5.0")
        assert fetch.called

    def test_user_creates_progress_window_with_default_services(self) -> None:
        """Default services should instantiate ProgressWindow on demand."""
        parent = MagicMock()
        show_only_on_update = True
        progress_window = MagicMock()
        with patch(
            "ardupilot_methodic_configurator.frontend_tkinter_parameter_editor.ProgressWindow",
            return_value=progress_window,
        ) as mock_progress:
            services = ParameterEditorUiServices.default()
            window = services.create_progress_window(parent, "Title", "Template", show_only_on_update)

        mock_progress.assert_called_once_with(
            parent,
            "Title",
            "Template",
            only_show_when_update_progress_called=True,
            auto_close_on_complete=True,
        )
        assert window is progress_window


# ============================== PARAMETER FILE FLOW ==============================


class TestWindowSizing:
    """Keep navigation controls visible while respecting the user's window size."""

    @pytest.mark.parametrize("destroy_target", ["main-frame", "parameter-area"])
    def test_user_can_close_editor_with_resize_queued(
        self, parameter_editor_window: ParameterEditorWindow, layout_root: tk.Tk, destroy_target: str
    ) -> None:
        """
        A deferred layout fit must not touch widgets destroyed before Tk runs it.

        GIVEN: A real editor frame with a parameter area and one queued resize
        WHEN: The frame or parameter area is destroyed before idle tasks run
        THEN: Tk reports no callback error and the queued job is cleared
        """
        editor = parameter_editor_window
        editor.root = layout_root
        editor.main_frame = ttk.Frame(layout_root)
        editor.main_frame.pack()
        editor.parameter_area_container = ttk.Frame(editor.main_frame)
        editor.parameter_area_container.pack()
        editor._bind_parameter_layout_events()

        try:
            with patch.object(layout_root, "report_callback_exception") as report_callback_exception:
                editor._on_main_frame_resize(tk.Event())
                resize_job = editor._parameter_area_resize_job
                assert resize_job is not None
                editor._on_main_frame_resize(tk.Event())
                assert editor._parameter_area_resize_job == resize_job

                if destroy_target == "main-frame":
                    editor.main_frame.destroy()
                    assert resize_job not in layout_root.tk.call("after", "info")
                else:
                    editor.parameter_area_container.destroy()
                layout_root.update_idletasks()

                report_callback_exception.assert_not_called()
                assert resize_job not in layout_root.tk.call("after", "info")
                assert editor._parameter_area_resize_job is None
                assert not editor._parameter_area_resize_pending
        finally:
            if editor.main_frame.winfo_exists():
                editor.main_frame.destroy()

    @pytest.mark.parametrize("ambient_dpi", [96, 144], ids=["96dpi-desktop", "144dpi-desktop"])
    @pytest.mark.parametrize("fail", [False, True], ids=["success", "failure"])
    def test_layout_scenarios_restore_shared_display_settings(self, root: tk.Tk, ambient_dpi: int, fail: bool) -> None:
        """
        Fixed-pixel scenarios must not change the display used by later tests.

        GIVEN: A shared Tk root with a desktop DPI and a customized default font
        WHEN: A 96-DPI layout scenario completes or raises an error
        THEN: Its scaling, named fonts and theme are restored for the next user scenario
        """
        with _layout_display(root, ambient_dpi):
            tkfont.nametofont("TkDefaultFont", root=root).configure(family="Courier", size=14)
            style = ttk.Style(root)
            style.theme_use("clam")
            original_scaling = float(root.tk.call("tk", "scaling"))
            original_fonts = {
                name: tkfont.nametofont(name, root=root).configure() for name in tkfont.names(root) if name.startswith("Tk")
            }
            failure_message = "layout scenario failed"
            with (
                pytest.raises(RuntimeError, match=failure_message) if fail else nullcontext(),
                _layout_display(root),
            ):
                assert float(root.tk.call("tk", "scaling")) == pytest.approx(96 / 72, rel=0.01)
                default_font = tkfont.nametofont("TkDefaultFont", root=root)
                assert default_font.cget("size") == 10
                assert default_font.metrics("linespace") == tkfont.Font(root=root, family="Arial", size=10).metrics(
                    "linespace"
                )
                assert style.theme_use() == "alt"
                if fail:
                    raise RuntimeError(failure_message)
            assert float(root.tk.call("tk", "scaling")) == pytest.approx(original_scaling, rel=0.01)
            assert style.theme_use() == "clam"
            assert {name: tkfont.nametofont(name, root=root).configure() for name in original_fonts} == original_fonts

    @pytest.mark.parametrize("height", [500, 688], ids=["short-window", "768-screen"])
    @pytest.mark.parametrize("complexity", ["simple", "normal"])
    def test_user_can_reclaim_table_space_by_collapsing_information_sections(  # noqa: PLR0915 # pylint: disable=too-many-locals,too-many-statements
        self,
        parameter_editor_window: ParameterEditorWindow,
        root: tk.Tk,
        height: int,
        generate_event: Callable[..., None],
        complexity: str,
    ) -> None:
        """
        Collapsing progress and documentation gives space back to the parameter table.

        GIVEN: The real information sections and parameter table in a short editor window
        WHEN: The user collapses each section, changes steps and expands them again
        THEN: Table space grows, edits and section state survive, and navigation stays visible
        """
        editor = parameter_editor_window
        model = cast("MagicMock", editor.parameter_editor)
        model.get_last_configuration_step_number.return_value = 30
        model.get_sorted_phases_with_end_and_weight.return_value = {
            "Hardware setup": {"start": 1, "end": 10, "weight": 9},
            "Flight tuning": {"start": 10, "end": 30, "weight": 20},
        }
        model.get_documentation_frame_title.return_value = "Initial setup Documentation"
        model.get_documentation_text_and_url.side_effect = lambda key: (
            ("75", "") if key == "mandatory" else ("Setup guide", "https://ardupilot.org/")
        )
        model.parse_mandatory_level_percentage.return_value = (75, "Required setup")
        model.get_why_why_now_tooltip.return_value = "Configure the vehicle before flying."
        model.current_step_parameters = {"TEST_GAIN": ArduPilotParameter("TEST_GAIN", Par(0.2, "Gain"))}
        model.should_display_bitmask_parameter_editor_usage.return_value = False
        window = tk.Toplevel(root)
        window.geometry(f"990x{height}+0+0")
        window.update_idletasks()
        editor.root = window
        editor.gui_complexity = complexity
        editor.main_frame = ttk.Frame(window)
        editor.main_frame.place(width=990, height=height)
        header = ttk.Frame(editor.main_frame, height=100)
        header.pack(side="top", fill="x")
        header.pack_propagate(flag=False)

        try:
            with patch.object(
                parameter_editor_module.ProgramSettings,
                "get_setting",
                side_effect=lambda key: complexity if key == "gui_complexity" else False,
            ):
                editor._create_progress_and_documentation_widgets()
            editor.parameter_area_container = ttk.Frame(editor.main_frame)
            editor.parameter_area_container.pack(side="top", fill="both", expand=True)
            editor.parameter_container = editor.parameter_area_container
            table = parameter_editor_module.ParameterEditorTable(editor.parameter_container, model, editor)
            editor.parameter_editor_table = table
            table.pack(fill="both", expand=True)
            table.repopulate_table(show_only_differences=False, gui_complexity=complexity)
            buttons = ttk.Frame(editor.main_frame)
            buttons.pack(side="bottom", fill="x", pady=10)
            ttk.Button(buttons, text="Upload parameters\nand advance").pack()
            root.update_idletasks()
            editor._bind_parameter_layout_events()
            editor._resize_parameter_area_to_fit()
            root.update_idletasks()
            initial_table_height = editor.parameter_area_container.winfo_height()
            value_widget = table._new_value_widgets["TEST_GAIN"]
            value_widget.delete(0, tk.END)
            value_widget.insert(0, "0.15")
            docs = editor.documentation_frame.documentation_frame
            progress = editor.stage_progress_bar
            assert docs.expanded
            assert progress.expanded

            generate_event(docs.header_label, "<Button-1>")
            root.update_idletasks()
            after_docs_height = editor.parameter_area_container.winfo_height()
            assert after_docs_height > initial_table_height
            assert docs.header_label.winfo_ismapped()
            assert not docs.content_frame.winfo_ismapped()

            generate_event(progress.header_label, "<Button-1>")
            root.update_idletasks()
            assert editor.parameter_area_container.winfo_height() > after_docs_height
            assert progress.header_label.winfo_ismapped()
            assert not progress.content_frame.winfo_ismapped()
            model.get_documentation_frame_title.return_value = "Flight tuning Documentation"
            editor.documentation_frame.refresh_documentation_labels()
            progress.update_progress(15)
            assert not docs.expanded
            assert not progress.expanded
            assert docs.header_label.cget("text") == "▶ Flight tuning Documentation"
            assert cast("ttk.Progressbar", progress.phase_bars[1]["bar"]).cget("value") == 5
            assert editor.parameter_editor_table is table
            assert value_widget.get() == "0.15"
            assert buttons.winfo_height() == buttons.winfo_reqheight()
            assert buttons.winfo_y() + buttons.winfo_height() <= height - 10

            for section in (progress, docs):
                generate_event(section.header_label, "<Button-1>")
            root.update_idletasks()

            assert docs.content_frame.winfo_ismapped()
            assert progress.content_frame.winfo_ismapped()
            assert editor.parameter_area_container.winfo_height() == initial_table_height
            assert table._new_value_widgets["TEST_GAIN"] is value_widget
            assert value_widget.get() == "0.15"
            assert buttons.winfo_height() == buttons.winfo_reqheight()
            assert buttons.winfo_y() + buttons.winfo_height() <= height - 10
        finally:
            window.destroy()

    @pytest.mark.parametrize("height_option", [0, "0", pytest.param("pixel", id="truthy-tcl-pixel-zero")])
    def test_new_parameter_panes_are_measured_for_all_tk_zero_representations(
        self, parameter_editor_window: ParameterEditorWindow, height_option: int | str
    ) -> None:
        """
        Unset Tk distances must not prevent the new panes from being measured.

        GIVEN: Tk returns zero as an integer, string or truthy Tcl pixel object
        WHEN: A new parameter area is fitted with a resize callback queued
        THEN: Idle geometry is flushed before its height is fixed, without re-entry
        """
        editor = parameter_editor_window
        pixel_zero = MagicMock()
        pixel_zero.__str__.return_value = "0"
        container = cast("MagicMock", editor.parameter_area_container)
        container.cget.return_value = pixel_zero if height_option == "pixel" else height_option
        flushing = False

        def settle_geometry() -> None:
            nonlocal flushing
            assert not flushing, "Measuring panes must not recursively flush geometry"
            flushing = True
            editor._resize_parameter_area_to_fit()
            editor._on_main_frame_resize(tk.Event())
            flushing = False

        container.update_idletasks.side_effect = settle_geometry

        editor._resize_parameter_area_to_fit()

        container.update_idletasks.assert_called_once()
        container.configure.assert_called_once_with(height=600)
        cast("MagicMock", editor.root).after_idle.assert_not_called()
        assert not editor._parameter_area_resize_running

    @pytest.mark.parametrize("padding", [10, (10,), (10, 10), "10", "10 10", (4, 16), "4 16"])
    def test_bottom_buttons_keep_their_full_height(
        self, parameter_editor_window: ParameterEditorWindow, padding: int | tuple[int, ...] | str
    ) -> None:
        """
        Symmetric and asymmetric padding reserve space on both sides of the buttons.

        GIVEN: Fixed controls and two-line buttons with 20 pixels of total padding
        WHEN: The parameter table is fitted to the window
        THEN: The table leaves enough room for the full button row and all padding
        """
        editor = parameter_editor_window
        controls = []
        for height, pady in [(600, 2), (100, (2, 2)), (45, padding)]:
            widget = MagicMock()
            widget.winfo_manager.return_value = "pack"
            widget.winfo_reqheight.return_value = height
            widget.pack_info.return_value = {"pady": pady}
            widget.winfo_pixels.side_effect = int
            controls.append(widget)
        hidden_editor = MagicMock()
        hidden_editor.winfo_manager.return_value = ""
        editor.root.tk.splitlist.side_effect = lambda value: tuple(value.split())
        editor.main_frame.winfo_children.return_value = [*controls, editor.parameter_area_container, hidden_editor]
        editor.main_frame.winfo_height.return_value = 854

        editor._resize_parameter_area_to_fit()

        editor.parameter_area_container.configure.assert_called_once_with(height=81)

    @pytest.mark.parametrize(
        ("screen_height", "root_y", "requested_height", "scaling", "expected_height", "expected_y"),
        [
            (768, 69, 854, 1.0, 688, 40),
            (900, 121, 817, 1.0, 820, 40),
            (1080, 193, 931, 1.0, 931, 109),
            (1080, 193, 931, 1.5, 960, 60),
        ],
    )
    # pylint: disable-next=too-many-arguments, too-many-positional-arguments
    def test_startup_keeps_bottom_controls_on_screen(
        self,
        parameter_editor_window: ParameterEditorWindow,
        monitor_bounds: MagicMock,
        screen_height: int,
        root_y: int,
        requested_height: int,
        scaling: float,
        expected_height: int,
        expected_y: int,
    ) -> None:
        """
        Startup accounts for the window's position as well as the monitor height.

        GIVEN: The initial smaller window has already been centered
        WHEN: The final startup size is applied
        THEN: Its bottom remains within the monitor with room for desktop panels
        """
        editor = parameter_editor_window
        editor.dpi_scaling_factor = scaling
        monitor_bounds.return_value = MonitorBounds(0, 0, 1920, screen_height)
        editor.root.winfo_reqheight.return_value = requested_height
        editor.root.winfo_rooty.return_value = root_y
        editor.root.winfo_y.return_value = root_y
        editor.root.geometry.return_value = f"800x600+0+{root_y}"

        editor._fit_window_to_screen_height(initialize=True)

        editor.root.geometry.assert_any_call(f"{round(990 * scaling)}x{expected_height}+0+{expected_y}")
        assert expected_y + expected_height <= screen_height - round(40 * scaling)

    @pytest.mark.parametrize("component_name", [None, "Battery", "Motor"])
    def test_changing_steps_preserves_user_window_size(
        self, parameter_editor_window: ParameterEditorWindow, component_name: str | None
    ) -> None:
        """
        Repeated step changes preserve a manually resized window.

        GIVEN: A user resized the window to 1400 by 700 pixels
        WHEN: Several steps rebuild or hide the inline component editor
        THEN: The window retains its size even when widgets request more height
        """
        editor = parameter_editor_window
        editor.root.winfo_width.return_value = 1400
        editor.root.winfo_height.return_value = 700
        editor.root.winfo_rooty.return_value = 100
        editor.root.winfo_y.return_value = 100
        editor.root.winfo_reqheight.return_value = 1200

        with (
            patch.object(parameter_editor_module, "ComponentEditorWindow"),
            patch.object(parameter_editor_module, "ScrollFrame") as scroll_frame,
        ):
            scroll_frame.return_value.winfo_reqheight.return_value = 50
            scroll_frame.return_value.winfo_height.return_value = 1
            scroll_frame.return_value.view_port.winfo_reqheight.return_value = 272
            for _ in range(5):
                editor._update_inline_component_editor(component_name)

        editor.root.geometry.assert_not_called()

    def test_oversized_window_is_clamped_on_an_offset_monitor(
        self, parameter_editor_window: ParameterEditorWindow, monitor_bounds: MagicMock
    ) -> None:
        """
        Later sizing uses the active monitor, including negative desktop coordinates.

        GIVEN: An oversized user window on a monitor above and right of the primary one
        WHEN: A step changes
        THEN: Only the height and vertical position are clamped, preserving width
        """
        editor = parameter_editor_window
        monitor_bounds.return_value = MonitorBounds(1920, -900, 3520, 0)
        editor.root.winfo_width.return_value = 1400
        editor.root.winfo_height.return_value = 1200
        editor.root.winfo_rooty.return_value = -400
        editor.root.winfo_y.return_value = -400
        editor.root.winfo_x.return_value = 2000
        editor.root.geometry.return_value = "1400x1200+2000+-400"

        editor._fit_window_to_screen_height()

        editor.root.geometry.assert_any_call("1400x820+2000+-860")

    @pytest.mark.parametrize("screen_height", [768, 900])
    def test_decorated_window_settles_after_startup(
        self, parameter_editor_window: ParameterEditorWindow, monitor_bounds: MagicMock, screen_height: int
    ) -> None:
        """
        Repeated fits keep decorated X11 windows in the same place.

        GIVEN: Client coordinates include a five-pixel border and 23-pixel title bar
        WHEN: Startup sizes the editor and eight subsequent steps fit it again
        THEN: Neither axis drifts and the client bottom respects the panel margin
        """
        editor = parameter_editor_window
        monitor_bounds.return_value = MonitorBounds(0, 0, 1600, screen_height)
        frame = [167, 100, 990, 630]
        positions = []

        def geometry(value: str | None = None) -> str:
            if value is not None:
                match = re.fullmatch(r"(\d+)x(\d+)\+(-?\d+)\+(-?\d+)", value)
                assert match is not None
                width, height, x_pos, y_pos = map(int, match.groups())
                frame[:] = [x_pos, y_pos, width, height]
                positions.append(tuple(frame))
            return f"{frame[2]}x{frame[3]}+{frame[0]}+{frame[1]}"

        editor.root.geometry.side_effect = geometry
        editor.root.winfo_rootx.side_effect = editor.root.winfo_x.side_effect = lambda: frame[0] + 5
        editor.root.winfo_rooty.side_effect = editor.root.winfo_y.side_effect = lambda: frame[1] + 23
        editor.root.winfo_width.side_effect = lambda: frame[2]
        editor.root.winfo_height.side_effect = lambda: frame[3]
        editor.root.winfo_reqheight.return_value = 900

        editor._fit_window_to_screen_height(initialize=True)
        for _ in range(8):
            editor._fit_window_to_screen_height()

        assert positions == [(167, 17, 990, screen_height - 80)]
        assert editor.root.winfo_rooty() == 40
        assert editor.root.winfo_rooty() + editor.root.winfo_height() == screen_height - 40

    @pytest.mark.parametrize("height", [600, 730])
    def test_visible_window_at_top_edge_keeps_user_position(
        self, parameter_editor_window: ParameterEditorWindow, monitor_bounds: MagicMock, height: int
    ) -> None:
        """
        User positions inside the monitor need no correction.

        GIVEN: A decorated window at frame +100+0, entirely visible on a 768-pixel monitor
        WHEN: A step changes, even with less than the preferred margin
        THEN: Its size and position remain unchanged
        """
        editor = parameter_editor_window
        monitor_bounds.return_value = MonitorBounds(0, 0, 1366, 768)
        editor.root.winfo_rooty.return_value = 23
        editor.root.winfo_height.return_value = height

        editor._fit_window_to_screen_height()

        editor.root.geometry.assert_not_called()

    @pytest.mark.parametrize("mode", ["state", "-zoomed", "-fullscreen"])
    def test_step_changes_preserve_window_manager_mode(
        self, parameter_editor_window: ParameterEditorWindow, mode: str
    ) -> None:
        """
        The window manager retains control of maximised and full-screen windows.

        GIVEN: A window maximised by state, by X11 attributes, or in full screen
        WHEN: A step changes while its height exceeds the normal sizing limit
        THEN: Geometry is untouched and the table still fits the available space
        """
        editor = parameter_editor_window
        editor.root.winfo_height.return_value = 1200
        if mode == "state":
            editor.root.state.return_value = "zoomed"
        else:
            editor.root.attributes.side_effect = lambda attribute: "1" if attribute == mode else "0"

        editor._fit_window_to_screen_height()

        editor.root.geometry.assert_not_called()
        editor.parameter_area_container.configure.assert_called_once_with(height=600)

    def test_unsupported_zoom_attribute_still_allows_normal_window_fitting(
        self, parameter_editor_window: ParameterEditorWindow
    ) -> None:
        """
        Windows and macOS can omit the X11 zoom attribute.

        GIVEN: Querying -zoomed raises TclError but full screen is false
        WHEN: An oversized normal window is fitted
        THEN: Its height is reduced without an unsupported-attribute error
        """
        editor = parameter_editor_window
        editor.root.attributes.side_effect = [tk.TclError("unsupported attribute"), 0]
        editor.root.winfo_height.return_value = 1200

        editor._fit_window_to_screen_height()

        editor.root.geometry.assert_any_call("800x1000+0+40")

    def test_clamping_preserves_right_and_bottom_geometry_anchors(
        self, parameter_editor_window: ParameterEditorWindow
    ) -> None:
        """
        Negative WM geometry offsets retain their screen-edge anchor semantics.

        GIVEN: An oversized decorated window anchored 77 pixels right and 100 pixels bottom
        WHEN: Its client height and top are clamped to the monitor
        THEN: The right anchor stays unchanged and the bottom anchor accounts for resizing
        """
        editor = parameter_editor_window
        editor.root.geometry.return_value = "1400x1200-77-100"
        editor.root.winfo_width.return_value = 1400
        editor.root.winfo_height.return_value = 1200
        editor.root.winfo_rooty.return_value = -225

        editor._fit_window_to_screen_height()

        editor.root.geometry.assert_any_call("1400x1000-77-35")

    def test_wrapped_controls_refit_the_table_after_idle(self, parameter_editor_window: ParameterEditorWindow) -> None:
        """
        Narrowing the window leaves the full button row visible after labels wrap.

        GIVEN: The header initially requests 100 pixels and wraps after Configure
        WHEN: Several resize events arrive before idle layout completes
        THEN: A single deferred fit accounts for the new 115-pixel header height
        """
        editor = parameter_editor_window
        header = MagicMock()
        header.winfo_manager.return_value = "pack"
        header.winfo_reqheight.return_value = 100
        header.pack_info.return_value = {"pady": 0}
        header.winfo_pixels.side_effect = int
        editor.main_frame.winfo_children.return_value = [header, editor.parameter_area_container]

        editor._on_main_frame_resize(MagicMock())
        editor._on_main_frame_resize(MagicMock())
        editor.parameter_area_container.configure.assert_not_called()
        header.winfo_reqheight.return_value = 115
        editor.root.after_idle.call_args.args[0]()

        editor.root.after_idle.assert_called_once()
        editor.parameter_area_container.configure.assert_called_once_with(height=485)
        assert not editor._parameter_area_resize_pending

    @pytest.mark.parametrize(
        ("frame_height", "component_height", "table_height", "plugin_height"),
        [(600, 172, 120, None), (854, 304, 242, None), (600, 92, 200, 200)],
    )
    def test_component_fields_scroll_to_preserve_the_parameter_area(
        self,
        parameter_editor_window: ParameterEditorWindow,
        frame_height: int,
        component_height: int,
        table_height: int,
        plugin_height: int | None,
    ) -> None:
        """
        Component-heavy steps preserve useful table and plugin space on short screens.

        GIVEN: Fixed controls consume 300 pixels beside a 272-pixel component editor
        WHEN: The remaining space is allocated on small or large windows
        THEN: The table or left plugin gets usable height and component fields can scroll
        """
        editor = parameter_editor_window
        if plugin_height is not None:
            editor.current_plugin = {"placement": "left"}
            plugin_view = MagicMock()
            plugin_view.winfo_reqheight.return_value = plugin_height
            editor.current_plugin_view = plugin_view
        fixed_controls = MagicMock()
        fixed_controls.winfo_manager.return_value = "pack"
        fixed_controls.winfo_reqheight.return_value = 300
        fixed_controls.pack_info.return_value = {"pady": 0}
        fixed_controls.winfo_pixels.side_effect = int
        editor.inline_component_container.winfo_manager.return_value = "pack"
        editor.inline_component_container.pack_info.return_value = {"pady": 4}
        editor.inline_component_container.winfo_pixels.side_effect = int
        editor.inline_component_scroll_frame = MagicMock()
        editor.inline_component_scroll_frame.view_port.winfo_reqheight.return_value = 272
        editor.inline_component_scroll_frame.winfo_height.return_value = 100
        editor.inline_component_container.winfo_height.return_value = 124
        editor._inline_component_chrome_height = 0
        editor.main_frame.winfo_height.return_value = frame_height
        editor.main_frame.winfo_children.return_value = [
            fixed_controls,
            editor.inline_component_container,
            editor.parameter_area_container,
        ]

        editor._resize_parameter_area_to_fit()

        editor.inline_component_container.configure.assert_called_once_with(height=component_height)
        editor.inline_component_scroll_frame.canvas.configure.assert_called_once_with(height=280)
        editor.parameter_area_container.configure.assert_called_once_with(height=table_height)

    @pytest.mark.parametrize("scaling", [1.0, 1.5], ids=["96dpi", "144dpi"])
    def test_growing_window_never_shrinks_either_scrollable_panel(
        self, parameter_editor_window: ParameterEditorWindow, scaling: float
    ) -> None:
        """
        Each extra pixel of window height preserves both panels' visible content.

        GIVEN: Component fields overflow the space beside a scrollable parameter table
        WHEN: The user grows the window through the two panels' minimum-height boundary
        THEN: Neither panel shrinks or jumps, and together they use the available height
        """
        editor = parameter_editor_window
        editor.dpi_scaling_factor = scaling
        fixed_controls = MagicMock()
        fixed_controls.winfo_manager.return_value = "pack"
        fixed_controls.winfo_reqheight.return_value = 300
        fixed_controls.pack_info.return_value = {"pady": 0}
        fixed_controls.winfo_pixels.side_effect = int
        editor.inline_component_container.winfo_manager.return_value = "pack"
        editor.inline_component_container.pack_info.return_value = {"pady": 0}
        editor.inline_component_container.winfo_pixels.side_effect = int
        editor.inline_component_scroll_frame = MagicMock()
        editor.inline_component_scroll_frame.view_port.winfo_reqheight.return_value = 600
        editor.inline_component_scroll_frame.winfo_height.return_value = 100
        editor.inline_component_container.winfo_height.return_value = 100 + round(28 * scaling)
        editor._inline_component_chrome_height = 0
        editor.main_frame.winfo_children.return_value = [
            fixed_controls,
            editor.inline_component_container,
            editor.parameter_area_container,
        ]

        boundary = round(80 * scaling) + round(120 * scaling)
        previous_heights: tuple[int, int] | None = None
        for available_height in range(boundary - 5, boundary + 6):
            editor.main_frame.winfo_height.return_value = 300 + available_height
            editor._resize_parameter_area_to_fit()
            component_height = editor.inline_component_container.configure.call_args.kwargs["height"]
            table_height = editor.parameter_area_container.configure.call_args.kwargs["height"]
            assert component_height + table_height == available_height
            if previous_heights is not None:
                assert 0 <= component_height - previous_heights[0] <= 1
                assert 0 <= table_height - previous_heights[1] <= 1
            previous_heights = (component_height, table_height)

    def test_fixed_widget_growth_keeps_real_buttons_visible(
        self, parameter_editor_window: ParameterEditorWindow, layout_root: tk.Tk
    ) -> None:
        """
        Real Tk layout settles after the stage bar wraps at a narrower width.

        GIVEN: Normal mode displays eight labelled phases above the table and buttons
        WHEN: The window is narrowed in single jumps and Tk processes idle layout
        THEN: The button row stays fully visible and the table gives space to wrapping
        """
        root = tk.Toplevel(layout_root)
        root.geometry("1031x600")
        editor = parameter_editor_window
        editor.root = root
        editor.main_frame = ttk.Frame(root)
        editor.main_frame.place(width=1031, height=600)
        phases = {f"Configuration phase {number}": {"start": number, "end": number + 1} for number in range(8)}
        stage_bar = StageProgressBar(editor.main_frame, phases, 9, "normal")
        stage_bar.pack(side="top", fill="x")
        editor.parameter_area_container = ttk.Frame(editor.main_frame, height=500)
        editor.parameter_area_container.pack(side="top", fill="both", expand=True)
        buttons = ttk.Frame(editor.main_frame)
        buttons.pack(side="bottom", fill="x", pady=10)
        ttk.Button(buttons, text="Upload parameters\nand advance").pack()
        editor._bind_parameter_layout_events()

        try:
            root.update_idletasks()
            initial_header_height = stage_bar.winfo_reqheight()
            for width in (950, 800, 400):
                editor.main_frame.place_configure(width=width)
                root.update_idletasks()
                assert buttons.winfo_height() == buttons.winfo_reqheight()
                assert buttons.winfo_y() + buttons.winfo_height() <= editor.main_frame.winfo_height() - 10
                assert editor.parameter_area_container.winfo_height() + stage_bar.winfo_reqheight() == (
                    editor.main_frame.winfo_height() - buttons.winfo_reqheight() - 20
                )
            assert stage_bar.winfo_reqheight() > initial_header_height
        finally:
            root.destroy()

    @staticmethod
    def _assert_real_component_fields_visible(editor: ParameterEditorWindow, field_count: int) -> int:
        """Check settled panel geometry and reach the last field through its real canvas."""
        scroll_frame = editor.inline_component_scroll_frame
        assert scroll_frame is not None
        assert editor._inline_component_chrome_height > 0
        panel_height = editor.inline_component_container.winfo_height()
        assert panel_height == int(editor.inline_component_container.cget("height"))
        assert panel_height == editor.inline_component_container.winfo_reqheight()
        last_field = scroll_frame.view_port.winfo_children()[-1]
        assert scroll_frame.canvas.winfo_height() >= last_field.winfo_height() + 8
        assert editor.parameter_area_container.winfo_height() >= last_field.winfo_height() + 8
        if field_count == 3:
            assert panel_height == scroll_frame.view_port.winfo_reqheight() + 8 + editor._inline_component_chrome_height
            assert scroll_frame.canvas.winfo_height() >= scroll_frame.view_port.winfo_reqheight() + 8
        else:
            assert scroll_frame.view_port.winfo_reqheight() > scroll_frame.canvas.winfo_height()
            scroll_frame.canvas.yview_moveto(1)
            assert scroll_frame.canvas.yview()[0] > 0
        field_bottom = (
            scroll_frame.canvas.coords(scroll_frame.canvas_window)[1] + last_field.winfo_y() + last_field.winfo_height()
        )
        assert field_bottom <= scroll_frame.canvas.canvasy(scroll_frame.canvas.winfo_height()) + 1
        return panel_height

    @staticmethod
    def _assert_real_panels_grow_continuously(editor: ParameterEditorWindow, root: tk.Tk, fixed_height: int) -> None:
        """Exercise the actual Configure bindings across the allocation boundary."""
        boundary = round(80 * editor.dpi_scaling_factor) + round(120 * editor.dpi_scaling_factor)
        previous_heights: tuple[int, int] | None = None
        for available_height in range(boundary - 5, boundary + 6):
            editor.main_frame.place_configure(height=fixed_height + available_height)
            root.update_idletasks()
            panel_heights = (
                editor.inline_component_container.winfo_height(),
                editor.parameter_area_container.winfo_height(),
            )
            assert sum(panel_heights) == available_height
            if previous_heights is not None:
                assert all(
                    0 <= current - previous <= 1 for current, previous in zip(panel_heights, previous_heights, strict=True)
                )
            previous_heights = panel_heights

    @pytest.mark.parametrize(
        "defer_geometry",
        [
            pytest.param(
                False,
                id="immediate",
                marks=pytest.mark.skipif(
                    parameter_editor_module.is_macos_sequoia_or_older(),
                    reason="Synchronous Tk layout can hang on Sequoia and older; these hosts use deferred layout.",
                ),
            ),
            pytest.param(True, id="sequoia"),
        ],
    )
    @pytest.mark.parametrize("field_count", [3, 40], ids=["fitting-fields", "scrolling-fields"])
    @pytest.mark.parametrize(
        ("width", "height", "dpi"),
        [
            pytest.param(1920, 1000, 96, id="1920x1080"),
            pytest.param(1366, 688, 96, id="1366x768"),
            pytest.param(1600, 820, 96, id="1600x900"),
            pytest.param(1920, 960, 144, id="1920x1080-144dpi"),
            pytest.param(1100, 500, 96, id="1100x500-window"),
            pytest.param(1024, 516, 96, id="1024x600"),
            pytest.param(1280, 636, 96, id="1280x720"),
        ],
    )
    def test_real_component_fields_remain_accessible_after_rebuilding(  # pylint: disable=too-many-locals,too-many-arguments,too-many-positional-arguments
        self,
        parameter_editor_window: ParameterEditorWindow,
        layout_root: tk.Tk,
        width: int,
        height: int,
        dpi: int,
        field_count: int,
        defer_geometry: bool,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """
        A scrolling component editor keeps both fields and parameter rows accessible.

        GIVEN: Real Tk widgets at the reported display widths, client heights and DPI
        WHEN: Equal-height editors are rebuilt consecutively and across a component-less step
        THEN: Fitting fields stay fully visible, overflowing fields scroll, and buttons remain visible
        """
        root = layout_root
        monkeypatch.setattr(parameter_editor_module, "is_macos_sequoia_or_older", lambda: defer_geometry)
        editor = parameter_editor_window
        _set_layout_dpi(root, dpi)
        field_font = tkfont.Font(root=root, family="Arial", size=10)
        assert float(root.tk.call("tk", "scaling")) == pytest.approx(dpi / 72, rel=0.01)
        editor.dpi_scaling_factor = dpi / 96
        editor.root = root
        editor.main_frame = ttk.Frame(root)
        editor.main_frame.place(width=width, height=height)
        header = ttk.Frame(editor.main_frame, height=round((200 if field_count == 3 else 300) * editor.dpi_scaling_factor))
        header.pack(side="top", fill="x")
        header.pack_propagate(flag=False)
        editor.inline_component_container = ttk.LabelFrame(editor.main_frame)
        editor.parameter_area_container = ttk.Frame(editor.main_frame, height=500)
        editor.parameter_area_container.pack(side="top", fill="both", expand=True)
        buttons = ttk.Frame(editor.main_frame)
        buttons.pack(side="bottom", fill="x", pady=10)
        ttk.Button(buttons, text="Upload parameters\nand advance").pack()
        editor._bind_parameter_layout_events()

        def create_component_editor(*_args: object, embedded_parent_frame: tk.Widget, **_kwargs: object) -> MagicMock:
            def populate(_name: str) -> None:
                for _ in range(field_count):
                    ttk.Entry(embedded_parent_frame, font=field_font).pack(side="top", fill="x")

            return MagicMock(populate_single_component=MagicMock(side_effect=populate))

        try:
            initial_panel_height: int | None = None
            with patch.object(parameter_editor_module, "ComponentEditorWindow", side_effect=create_component_editor):
                for name in ("Battery", "Motor", "Battery", None, "Motor", "Battery"):
                    editor._update_inline_component_editor(name)
                    root.update_idletasks()
                    assert editor.main_frame.winfo_width() == width
                    assert editor.main_frame.winfo_height() == height
                    assert buttons.winfo_height() == buttons.winfo_reqheight()
                    assert buttons.winfo_y() + buttons.winfo_height() <= height - 10
                    if name is None:
                        assert editor.inline_component_scroll_frame is None
                        assert editor.inline_component_container.winfo_manager() == ""
                        assert editor.parameter_area_container.winfo_height() == (
                            height - header.winfo_reqheight() - buttons.winfo_reqheight() - 20
                        )
                        continue
                    panel_height = self._assert_real_component_fields_visible(editor, field_count)
                    if initial_panel_height is None:
                        initial_panel_height = panel_height
                    assert panel_height == initial_panel_height
                if field_count == 40:
                    fixed_height = header.winfo_reqheight() + buttons.winfo_reqheight() + 20
                    self._assert_real_panels_grow_continuously(editor, root, fixed_height)
        finally:
            editor.main_frame.destroy()
            root.update_idletasks()


class TestParameterFileSelection:
    """Exercise the behaviours around selecting and loading parameter files."""

    def test_window_initialization_sets_attributes(self, parameter_editor: MagicMock) -> None:
        """ParameterEditorWindow stores dependencies and GUI settings during init."""
        parameter_editor.get_last_configuration_step_number.return_value = None

        def fake_get_setting(key: str) -> object:
            return {"gui_complexity": "normal", "annotate_docs_into_param_files": False}.get(key, False)

        with (
            patch("tkinter.Tk", _DummyTkRoot),
            patch.object(ParameterEditorWindow, "_create_conf_widgets"),
            patch.object(
                ParameterEditorWindow, "_create_parameter_area_widgets", autospec=True, side_effect=_configure_layout_stubs
            ),
            patch(
                "ardupilot_methodic_configurator.frontend_tkinter_parameter_editor.DocumentationFrame",
                return_value=MagicMock(documentation_frame=MagicMock()),
            ),
            patch("ardupilot_methodic_configurator.frontend_tkinter_base_window.ttk.Style"),
            patch(
                "ardupilot_methodic_configurator.frontend_tkinter_font.safe_font_nametofont",
                return_value=None,
            ),
            patch("ardupilot_methodic_configurator.frontend_tkinter_parameter_editor.FreeDesktop.setup_startup_notification"),
            patch(
                "ardupilot_methodic_configurator.frontend_tkinter_parameter_editor.UsagePopupWindow.should_display",
                return_value=False,
            ),
            patch(
                "ardupilot_methodic_configurator.frontend_tkinter_parameter_editor.ProgramSettings.get_setting",
                side_effect=fake_get_setting,
            ),
        ):
            window = ParameterEditorWindow(parameter_editor)

        assert window.parameter_editor is parameter_editor
        assert window.gui_complexity == "normal"
        assert window.current_plugin is None
        assert window.current_plugin_view is None
        assert window._requested_action is ParameterEditorAction.FINISHED
        assert not window._parameter_presence_runner.active
        assert window._parameter_presence_file is None

    def test_window_title_and_geometry_setup(self, parameter_editor: MagicMock) -> None:
        """Window title, geometry, and protocol handlers are configured during init."""
        parameter_editor.get_last_configuration_step_number.return_value = None

        with (
            patch("tkinter.Tk", _DummyTkRoot),
            patch.object(ParameterEditorWindow, "_create_conf_widgets"),
            patch.object(
                ParameterEditorWindow, "_create_parameter_area_widgets", autospec=True, side_effect=_configure_layout_stubs
            ),
            patch(
                "ardupilot_methodic_configurator.frontend_tkinter_parameter_editor.DocumentationFrame",
                return_value=MagicMock(documentation_frame=MagicMock()),
            ),
            patch("ardupilot_methodic_configurator.frontend_tkinter_base_window.ttk.Style"),
            patch(
                "ardupilot_methodic_configurator.frontend_tkinter_font.safe_font_nametofont",
                return_value=None,
            ),
            patch("ardupilot_methodic_configurator.frontend_tkinter_parameter_editor.FreeDesktop.setup_startup_notification"),
            patch(
                "ardupilot_methodic_configurator.frontend_tkinter_parameter_editor.UsagePopupWindow.should_display",
                return_value=False,
            ),
            patch(
                "ardupilot_methodic_configurator.frontend_tkinter_parameter_editor.ProgramSettings.get_setting",
                side_effect=lambda key: "normal" if key == "gui_complexity" else False,
            ),
            # Suppress Win32 DPI so _DummyTkRoot.winfo_fpixels(96) drives scaling=1.0
            # at any real system DPI setting.
            patch.object(BaseWindow, "_get_win32_system_dpi", return_value=0),
        ):
            window = ParameterEditorWindow(parameter_editor)

        root = cast("_DummyTkRoot", window.root)
        root.title.assert_called_once()
        root.geometry.assert_any_call("990x630")
        root.protocol.assert_called_once_with("WM_DELETE_WINDOW", ANY)

    def test_stage_progress_bar_initializes_when_steps_known(self, parameter_editor: MagicMock) -> None:
        """Stage progress bar only appears when the configuration has multiple steps."""
        parameter_editor.get_last_configuration_step_number.return_value = 5
        parameter_editor.get_sorted_phases_with_end_and_weight.return_value = [
            ("Phase 1", 1, 1.0),
            ("Phase 2", 2, 1.0),
        ]

        with (
            patch("tkinter.Tk", _DummyTkRoot),
            patch.object(ParameterEditorWindow, "_create_conf_widgets"),
            patch.object(
                ParameterEditorWindow, "_create_parameter_area_widgets", autospec=True, side_effect=_configure_layout_stubs
            ),
            patch(
                "ardupilot_methodic_configurator.frontend_tkinter_parameter_editor.DocumentationFrame",
                return_value=MagicMock(documentation_frame=MagicMock()),
            ),
            patch("ardupilot_methodic_configurator.frontend_tkinter_base_window.ttk.Style"),
            patch(
                "ardupilot_methodic_configurator.frontend_tkinter_font.safe_font_nametofont",
                return_value=None,
            ),
            patch("ardupilot_methodic_configurator.frontend_tkinter_parameter_editor.FreeDesktop.setup_startup_notification"),
            patch(
                "ardupilot_methodic_configurator.frontend_tkinter_parameter_editor.UsagePopupWindow.should_display",
                return_value=False,
            ),
            patch(
                "ardupilot_methodic_configurator.frontend_tkinter_parameter_editor.ProgramSettings.get_setting",
                side_effect=["normal", False],
            ),
            patch(
                "ardupilot_methodic_configurator.frontend_tkinter_parameter_editor.StageProgressBar",
                return_value=MagicMock(pack=MagicMock()),
            ) as mock_stage,
        ):
            window = ParameterEditorWindow(parameter_editor)

        mock_stage.assert_called_once_with(
            window.main_frame,
            parameter_editor.get_sorted_phases_with_end_and_weight.return_value,
            5,
            window.gui_complexity,
        )
        mock_stage.return_value.pack.assert_called_once_with(side=tk.TOP, fill="x", expand=False, pady=(2, 2), padx=(4, 4))
        assert window.stage_progress_bar is mock_stage.return_value


class TestUsagePopupScheduling:
    """Ensure the parameter editor schedules its usage popup correctly."""

    @contextmanager
    def _window_with_common_patches(
        self,
        parameter_editor: MagicMock,
        *,
        should_display: bool,
    ) -> Generator[tuple[ParameterEditorWindow, MagicMock], None, None]:
        parameter_editor.get_last_configuration_step_number.return_value = None

        def fake_get_setting(key: str) -> object:
            return {"gui_complexity": "normal", "annotate_docs_into_param_files": False}.get(key, False)

        with (
            patch("tkinter.Tk", _DummyTkRoot),
            patch.object(ParameterEditorWindow, "_create_conf_widgets"),
            patch.object(
                ParameterEditorWindow, "_create_parameter_area_widgets", autospec=True, side_effect=_configure_layout_stubs
            ),
            patch(
                "ardupilot_methodic_configurator.frontend_tkinter_parameter_editor.DocumentationFrame",
                return_value=MagicMock(documentation_frame=MagicMock()),
            ),
            patch("ardupilot_methodic_configurator.frontend_tkinter_base_window.ttk.Style"),
            patch(
                "ardupilot_methodic_configurator.frontend_tkinter_font.safe_font_nametofont",
                return_value=None,
            ),
            patch("ardupilot_methodic_configurator.frontend_tkinter_parameter_editor.FreeDesktop.setup_startup_notification"),
            patch(
                "ardupilot_methodic_configurator.frontend_tkinter_parameter_editor.ProgramSettings.get_setting",
                side_effect=fake_get_setting,
            ),
            patch(
                "ardupilot_methodic_configurator.frontend_tkinter_parameter_editor.UsagePopupWindow.should_display",
                return_value=should_display,
            ),
            patch(
                "ardupilot_methodic_configurator.frontend_tkinter_parameter_editor.display_parameter_editor_usage_popup"
            ) as mock_display,
        ):
            window = ParameterEditorWindow(parameter_editor)
            yield window, mock_display

    def test_usage_popup_runs_when_enabled(self, parameter_editor: MagicMock) -> None:
        """Parameter editor schedules its usage popup when user preference allows it."""
        with self._window_with_common_patches(parameter_editor, should_display=True) as (window, mock_display):
            root = cast("_DummyTkRoot", window.root)
            popup_calls = [call for call in root.after.call_args_list if call.args[0] == 100]
            assert len(popup_calls) == 1
            popup_callback = popup_calls[0].args[1]
            popup_callback()
            mock_display.assert_called_once_with(root)

    def test_usage_popup_not_scheduled_when_disabled(self, parameter_editor: MagicMock) -> None:
        """Preference disabling the popup prevents the helper from being scheduled."""
        with self._window_with_common_patches(parameter_editor, should_display=False) as (window, mock_display):
            root = cast("_DummyTkRoot", window.root)
            assert all(call.args[0] != 100 for call in root.after.call_args_list)
            mock_display.assert_not_called()


class TestRunLoop:
    """Ensure the run helper starts Tk's event loop."""

    def test_run_enters_mainloop(self, parameter_editor_window: ParameterEditorWindow) -> None:
        parameter_editor_window.root.mainloop = MagicMock()

        result = parameter_editor_window.run()

        parameter_editor_window.root.mainloop.assert_called_once_with()
        assert result is ParameterEditorAction.FINISHED

    def test_standalone_harness_handles_edit_components_action(self) -> None:
        """The standalone module reopens the component editor and rebuilds its parameter model."""
        events: list[str] = []
        models = [MagicMock(current_file="04_board_orientation.param"), MagicMock(current_file="12_battery.param")]
        model_iterator = iter(models)
        windows = [MagicMock(), MagicMock()]
        windows[0].run.side_effect = lambda: (
            setattr(models[0], "current_file", "12_battery.param") or ParameterEditorAction.EDIT_COMPONENTS
        )
        windows[1].run.return_value = ParameterEditorAction.FINISHED
        component_window = MagicMock()
        component_window.root.mainloop.side_effect = lambda: events.append("component editor")
        flight_controller = MagicMock()
        filesystem = MagicMock(vehicle_type="ArduCopter")

        with (
            patch.object(
                parameter_editor_module,
                "ParameterEditor",
                side_effect=lambda *_args: next(model_iterator),
            ) as make_model,
            patch.object(parameter_editor_module, "ParameterEditorWindow", side_effect=windows),
            patch.object(parameter_editor_module, "ComponentEditorWindow", return_value=component_window),
        ):
            parameter_editor_module.run_standalone_parameter_editor(flight_controller, filesystem)

        assert [call.args[0] for call in make_model.call_args_list] == [
            "04_board_orientation.param",
            "12_battery.param",
        ]
        component_window.set_vehicle_type_and_version.assert_called_once_with(
            "ArduCopter", flight_controller.info.flight_sw_version_and_type
        )
        component_window.populate_frames.assert_called_once_with()
        assert events == ["component editor"]


class TestWidgetFactoryMethods:
    """Cover the widget factory helpers inside the parameter editor window."""

    @pytest.mark.parametrize(
        ("is_fc_connected", "expected_state"),
        [(True, "normal"), (False, "disabled")],
    )
    def test_fc_banner_button_reflects_connection_state(
        self,
        parameter_editor: MagicMock,
        is_fc_connected: bool,
        expected_state: str,
    ) -> None:
        """
        FC banner button is available only when the flight controller is connected.

        GIVEN: The parameter editor reports a connected or disconnected flight controller
        WHEN: Configuration widgets are created
        THEN: The FC banner button has the matching enabled state
        """
        editor = _create_editor(parameter_editor)
        editor.main_frame = MagicMock()
        parameter_editor.is_fc_connected = is_fc_connected
        parameter_editor.parameter_files.return_value = ["01_initial.param"]
        parameter_editor.get_vehicle_directory.return_value = "vehicle_dir"

        directory_widget = MagicMock()
        button_widgets: dict[Callable[..., None], MagicMock] = {}

        def create_button(_parent: object, *, command: Callable[..., None], **_kwargs: object) -> MagicMock:
            button = MagicMock()
            button_widgets[command] = button
            return button

        with (
            patch("ardupilot_methodic_configurator.frontend_tkinter_parameter_editor.ttk.Frame", return_value=MagicMock()),
            patch("ardupilot_methodic_configurator.frontend_tkinter_parameter_editor.ttk.Label", return_value=MagicMock()),
            patch(
                "ardupilot_methodic_configurator.frontend_tkinter_parameter_editor.get_widget_font_family_and_size",
                return_value=("TkDefaultFont", 10),
            ),
            patch("ardupilot_methodic_configurator.frontend_tkinter_parameter_editor.ttk.Style"),
            patch(
                "ardupilot_methodic_configurator.frontend_tkinter_parameter_editor.VehicleDirectorySelectionWidgets",
                return_value=directory_widget,
            ),
            patch(
                "ardupilot_methodic_configurator.frontend_tkinter_parameter_editor.AutoResizeCombobox",
                return_value=MagicMock(),
            ),
            patch(
                "ardupilot_methodic_configurator.frontend_tkinter_parameter_editor.ttk.Button",
                side_effect=create_button,
            ),
            patch("ardupilot_methodic_configurator.frontend_tkinter_parameter_editor.show_tooltip"),
            patch.object(
                ParameterEditorWindow,
                "put_image_in_label",
                return_value=MagicMock(pack=MagicMock(), bind=MagicMock()),
            ),
        ):
            editor._create_conf_widgets("__VERSION__")

        button_widgets[editor.on_fc_banner_click].configure.assert_called_once_with(state=expected_state)
        button_widgets[editor.on_zip_vehicle_for_forum_help_click].configure.assert_called_once_with(state="normal")

    def test_user_can_open_the_flight_controller_banner(self, parameter_editor_window: ParameterEditorWindow) -> None:
        """
        User can open the latest flight-controller banner from the parameter editor.

        GIVEN: Captured banner text is available in the data model
        WHEN: User clicks the FC banner action
        THEN: A banner window opens with the captured text
        """
        banner_text = ["ArduCopter V4.5.0", "ChibiOS: abc1234"]
        parameter_editor_window.parameter_editor.get_fc_banner_text.return_value = banner_text

        with patch(
            "ardupilot_methodic_configurator.frontend_tkinter_parameter_editor.FlightControllerBannerWindow"
        ) as banner_window:
            parameter_editor_window.on_fc_banner_click()

        banner_window.assert_called_once_with(
            parameter_editor_window.root,
            banner_text,
            parameter_editor_window.parameter_editor.get_fc_status_text.return_value,
            parameter_editor_window.parameter_editor.fc_parameters,
            status_text_provider=parameter_editor_window.parameter_editor.poll_fc_status_text,
            navigation_lock=parameter_editor_window.navigation_lock,
        )

    @pytest.mark.parametrize("parent_exists", [True, False])
    def test_diagnostics_pauses_plugin_receivers_until_closed(
        self, parameter_editor_window: ParameterEditorWindow, parent_exists: bool
    ) -> None:
        """GIVEN a polling plugin, WHEN diagnostics opens, THEN polling stops and resumes only after closing."""
        editor = parameter_editor_window
        plugin = MagicMock(spec=["on_deactivate", "on_activate"])
        editor.current_plugin_view = plugin
        editor.root.winfo_exists.return_value = parent_exists
        popup = MagicMock()

        def create_banner(*_args: object, **_kwargs: object) -> MagicMock:
            plugin.on_deactivate.assert_called_once_with()
            return popup

        def wait_for_close(_root: object) -> None:
            plugin.on_deactivate.assert_called_once_with()
            plugin.on_activate.assert_not_called()

        editor.root.wait_window.side_effect = wait_for_close
        with patch.object(parameter_editor_module, "FlightControllerBannerWindow", side_effect=create_banner):
            editor.on_fc_banner_click()

        editor.root.wait_window.assert_called_once_with(popup.root)
        if parent_exists:
            plugin.on_activate.assert_called_once_with()
        else:
            plugin.on_activate.assert_not_called()

    def test_plugin_receiver_resumes_when_diagnostics_cannot_open(
        self, parameter_editor_window: ParameterEditorWindow
    ) -> None:
        """GIVEN a polling plugin, WHEN popup creation fails, THEN plugin monitoring can continue."""
        editor = parameter_editor_window
        plugin = MagicMock(spec=["on_deactivate", "on_activate"])
        editor.current_plugin_view = plugin
        editor.root.winfo_exists.return_value = True
        with (
            patch.object(parameter_editor_module, "FlightControllerBannerWindow", side_effect=tk.TclError("closed")),
            pytest.raises(tk.TclError, match="closed"),
        ):
            editor.on_fc_banner_click()

        plugin.on_deactivate.assert_called_once_with()
        plugin.on_activate.assert_called_once_with()

    @pytest.mark.parametrize("partial_hook", ["on_suspend", "on_resume"])
    def test_incomplete_suspend_interface_keeps_legacy_plugin_safety_cleanup(
        self, parameter_editor_window: ParameterEditorWindow, partial_hook: str
    ) -> None:
        """
        Incomplete optional hooks must not bypass existing safety cleanup.

        GIVEN: A plugin with only one of the optional suspend/resume hooks
        WHEN: Diagnostics opens and closes
        THEN: Both legacy lifecycle hooks run and the incomplete optional hook is ignored
        """
        editor = parameter_editor_window
        plugin = MagicMock(spec=["on_deactivate", "on_activate", partial_hook])
        editor.current_plugin_view = plugin
        editor.root.winfo_exists.return_value = True
        with patch.object(parameter_editor_module, "FlightControllerBannerWindow"):
            editor.on_fc_banner_click()
        plugin.on_deactivate.assert_called_once_with()
        plugin.on_activate.assert_called_once_with()
        getattr(plugin, partial_hook).assert_not_called()

    @pytest.mark.parametrize("plugin_replaced", [False, True])
    def test_suspended_plugin_does_not_resume_after_parent_or_plugin_is_removed(
        self, parameter_editor_window: ParameterEditorWindow, plugin_replaced: bool
    ) -> None:
        """
        Diagnostics must not restart receivers for a removed view.

        GIVEN: A plugin offering state-preserving suspend/resume hooks
        WHEN: The parent closes or the plugin is replaced while diagnostics is open
        THEN: The old view remains suspended and legacy lifecycle hooks do not run
        """
        editor = parameter_editor_window
        plugin = MagicMock(spec=["on_suspend", "on_resume", "on_deactivate", "on_activate"])
        editor.current_plugin_view = plugin
        editor.root.winfo_exists.return_value = plugin_replaced

        def remove_owner(_root: object) -> None:
            if plugin_replaced:
                editor.current_plugin_view = None

        editor.root.wait_window.side_effect = remove_owner
        with patch.object(parameter_editor_module, "FlightControllerBannerWindow"):
            editor.on_fc_banner_click()
        plugin.on_suspend.assert_called_once_with(PluginPauseReason.EXCLUSIVE_OPERATION)
        plugin.on_resume.assert_not_called()
        plugin.on_deactivate.assert_not_called()
        plugin.on_activate.assert_not_called()

    def test_busy_controller_does_not_pause_plugin_or_open_diagnostics(
        self, parameter_editor_window: ParameterEditorWindow
    ) -> None:
        """GIVEN an FC operation in progress, WHEN diagnostics is requested, THEN the existing owner continues."""
        editor = parameter_editor_window
        plugin = MagicMock(spec=["on_deactivate", "on_activate"])
        editor.current_plugin_view = plugin
        editor.navigation_lock.acquire(plugin)
        with patch.object(parameter_editor_module, "FlightControllerBannerWindow") as banner_window:
            editor.on_fc_banner_click()

        banner_window.assert_not_called()
        plugin.on_deactivate.assert_not_called()
        plugin.on_activate.assert_not_called()

    @pytest.mark.parametrize("plugin_hooks", [("on_suspend", "on_resume"), ("on_deactivate", "on_activate")])
    def test_diagnostics_is_refused_while_file_browser_is_open(
        self, parameter_editor_window: ParameterEditorWindow, plugin_hooks: tuple[str, str]
    ) -> None:
        """
        Keep diagnostics from consuming replies intended for the flight-controller file browser.

        GIVEN: The file browser is open without holding the navigation lock, as on macOS
        WHEN: The user requests diagnostics
        THEN: The browser stays open, no diagnostics reader starts, and the plugin keeps running
        """
        editor = parameter_editor_window
        browser = MagicMock()
        browser.root.winfo_exists.return_value = True
        editor._file_browser_window = browser
        plugin = MagicMock(spec=plugin_hooks)
        editor.current_plugin_view = plugin
        assert not editor.navigation_lock.locked

        with patch.object(parameter_editor_module, "FlightControllerBannerWindow") as banner_window:
            editor.on_fc_banner_click()

        banner_window.assert_not_called()
        editor.root.wait_window.assert_not_called()
        editor.parameter_editor.get_fc_banner_text.assert_not_called()
        editor.parameter_editor.poll_fc_status_text.assert_not_called()
        editor.ui.show_error.assert_called_once_with(
            "File browser is open",
            "Close the flight-controller file browser before opening diagnostics.",
        )
        browser.root.destroy.assert_not_called()
        assert editor._file_browser_window is browser
        assert not plugin.mock_calls
        assert not editor.navigation_lock.locked

    @pytest.mark.parametrize("browser_destroyed", [False, True])
    def test_user_can_open_diagnostics_after_file_browser_is_destroyed(
        self, parameter_editor_window: ParameterEditorWindow, browser_destroyed: bool
    ) -> None:
        """
        A stale browser reference must not prevent diagnostics from opening.

        GIVEN: The file browser has closed but the editor still references its window
        WHEN: The user requests diagnostics and Tk reports a missing window or interpreter
        THEN: Diagnostics opens without reporting that the file browser is open
        """
        editor = parameter_editor_window
        browser = MagicMock()
        browser.root.winfo_exists.return_value = False
        if browser_destroyed:
            browser.root.winfo_exists.side_effect = tk.TclError("application has been destroyed")
        editor._file_browser_window = browser

        with patch.object(parameter_editor_module, "FlightControllerBannerWindow") as banner_window:
            editor.on_fc_banner_click()

        banner_window.assert_called_once()
        editor.root.wait_window.assert_called_once_with(banner_window.return_value.root)
        editor.ui.show_error.assert_not_called()
        if browser_destroyed:
            assert editor._file_browser_window is None

    def test_create_conf_widgets_configures_combobox(self, parameter_editor: MagicMock) -> None:
        editor = _create_editor(parameter_editor)
        editor.main_frame = MagicMock()
        editor.gui_complexity = "normal"
        parameter_editor.parameter_files.return_value = ["01_initial.param"]
        parameter_editor.current_file = "01_initial.param"
        parameter_editor.get_vehicle_directory.return_value = "vehicle_dir"

        directory_widget = MagicMock()
        directory_widget.container_frame = MagicMock()

        with (
            patch("ardupilot_methodic_configurator.frontend_tkinter_parameter_editor.ttk.Frame", return_value=MagicMock()),
            patch("ardupilot_methodic_configurator.frontend_tkinter_parameter_editor.ttk.Label", return_value=MagicMock()),
            patch(
                "ardupilot_methodic_configurator.frontend_tkinter_parameter_editor.VehicleDirectorySelectionWidgets",
                return_value=directory_widget,
            ) as mock_dir_widgets,
            patch(
                "ardupilot_methodic_configurator.frontend_tkinter_parameter_editor.AutoResizeCombobox",
                return_value=MagicMock(),
            ) as mock_combobox,
            patch("ardupilot_methodic_configurator.frontend_tkinter_parameter_editor.show_tooltip"),
            patch.object(
                ParameterEditorWindow,
                "put_image_in_label",
                return_value=MagicMock(pack=MagicMock(), bind=MagicMock()),
            ),
        ):
            editor._create_conf_widgets("__VERSION__")

        mock_dir_widgets.assert_called_once()
        mock_combobox.assert_called_once()
        mock_combobox.return_value.bind.assert_called_once_with(
            "<<ComboboxSelected>>",
            editor.on_param_file_combobox_change,
        )

    def test_simple_gui_skips_checkbox_tooltips(self, parameter_editor: MagicMock) -> None:
        editor = _create_editor(parameter_editor)
        editor.main_frame = MagicMock()
        editor.gui_complexity = "simple"
        parameter_editor.parameter_documentation_available.return_value = True

        parameter_table = MagicMock(pack=MagicMock())
        only_changed_checkbox = MagicMock(pack=MagicMock())
        annotate_checkbox = MagicMock(pack=MagicMock())

        with (
            patch(
                "ardupilot_methodic_configurator.frontend_tkinter_parameter_editor.ProgramSettings.get_setting",
                return_value=False,
            ),
            patch(
                "ardupilot_methodic_configurator.frontend_tkinter_parameter_editor.ParameterEditorTable",
                return_value=parameter_table,
            ),
            patch(
                "ardupilot_methodic_configurator.frontend_tkinter_parameter_editor.ttk.Frame",
                return_value=MagicMock(pack=MagicMock()),
            ),
            patch(
                "ardupilot_methodic_configurator.frontend_tkinter_parameter_editor.ttk.Checkbutton",
                side_effect=[only_changed_checkbox, annotate_checkbox],
            ),
            patch(
                "ardupilot_methodic_configurator.frontend_tkinter_parameter_editor.ttk.Button",
                return_value=MagicMock(configure=MagicMock(), pack=MagicMock()),
            ),
            patch("ardupilot_methodic_configurator.frontend_tkinter_parameter_editor.show_tooltip") as mock_tooltip,
            patch.object(ParameterEditorWindow, "repopulate_parameter_table"),
        ):
            editor._create_parameter_area_widgets()

        only_changed_checkbox.pack.assert_not_called()
        annotate_checkbox.pack.assert_not_called()
        for call in mock_tooltip.call_args_list:
            assert call.args[0] is not only_changed_checkbox
            assert call.args[0] is not annotate_checkbox

    def test_update_inline_component_editor_hides_container_when_component_is_removed(
        self, parameter_editor: MagicMock
    ) -> None:
        editor = _create_editor(parameter_editor)
        editor.inline_component_container = MagicMock(
            pack=MagicMock(), pack_forget=MagicMock(), winfo_children=MagicMock(return_value=[]), configure=MagicMock()
        )
        editor._inline_component_name = "Motor"
        editor.inline_component_editor = MagicMock()

        editor._update_inline_component_editor(None)

        editor.inline_component_container.pack_forget.assert_called_once()
        editor.inline_component_container.configure.assert_called_once_with(text="")
        assert editor.inline_component_editor is None
        assert editor._inline_component_name is None

    def test_create_parameter_area_widgets_sets_skip_button_state(self, parameter_editor: MagicMock) -> None:
        editor = _create_editor(parameter_editor)
        editor.main_frame = MagicMock()
        editor.gui_complexity = "simple"
        parameter_editor.parameter_documentation_available.return_value = True
        parameter_editor.is_fc_connected = True
        parameter_editor.is_mavftp_supported = False
        parameter_editor.is_configuration_step_optional.return_value = False

        parameter_table = MagicMock(pack=MagicMock())

        with (
            patch(
                "ardupilot_methodic_configurator.frontend_tkinter_parameter_editor.ProgramSettings.get_setting",
                side_effect=lambda _key: False,
            ),
            patch(
                "ardupilot_methodic_configurator.frontend_tkinter_parameter_editor.ParameterEditorTable",
                return_value=parameter_table,
            ),
            patch("ardupilot_methodic_configurator.frontend_tkinter_parameter_editor.ttk.Frame", return_value=MagicMock()),
            patch(
                "ardupilot_methodic_configurator.frontend_tkinter_parameter_editor.ttk.Checkbutton",
                return_value=MagicMock(pack=MagicMock()),
            ),
            patch(
                "ardupilot_methodic_configurator.frontend_tkinter_parameter_editor.ttk.Button",
                return_value=MagicMock(configure=MagicMock(), pack=MagicMock()),
            ) as mock_button,
            patch("ardupilot_methodic_configurator.frontend_tkinter_parameter_editor.show_tooltip"),
            patch.object(ParameterEditorWindow, "repopulate_parameter_table"),
        ):
            editor._create_parameter_area_widgets()

        mock_button.return_value.configure.assert_called_with(state="disabled")


class TestAnalyseLogClick:
    """Cover the on_analyse_log_click."""

    def test_user_cancels_file_dialog_returns_early(self, parameter_editor_window: ParameterEditorWindow) -> None:
        parameter_editor_window.ui.askopenfilename = MagicMock(return_value="")

        with patch("ardupilot_methodic_configurator.frontend_tkinter_parameter_editor.threading.Thread") as mock_thread:
            parameter_editor_window.on_analyse_log_click()

        # Assert
        mock_thread.assert_not_called()
        parameter_editor_window.ui.show_error.assert_not_called()

    def test_analysis_failure_shows_error_dialog(self, parameter_editor_window: ParameterEditorWindow) -> None:
        # Arrange
        parameter_editor_window.ui.askopenfilename = MagicMock(return_value="/fake/log.bin")

        # Capture the run_analysis closure from the thread constructor
        captured_targets: list = []

        def fake_thread(target: object, **_kwargs: object) -> MagicMock:
            captured_targets.append(target)
            t = MagicMock()
            t.is_alive.return_value = False
            return t

        with (
            patch(
                "ardupilot_methodic_configurator.frontend_tkinter_parameter_editor.threading.Thread",
                side_effect=fake_thread,
            ),
        ):
            parameter_editor_window.ui.extract_log_data = MagicMock(side_effect=RuntimeError("bad log"))
            parameter_editor_window.on_analyse_log_click()

            # run_analysis runs in a thread normally
            assert len(captured_targets) == 1
            captured_targets[0]()

            # check_done was scheduled via root.after
            check_done = parameter_editor_window.root.after.call_args_list[-1].args[1]
            check_done()

        # Assert
        parameter_editor_window.ui.show_error.assert_called_once()
        assert "Log Analysis Error" in parameter_editor_window.ui.show_error.call_args.args[0]
        parameter_editor_window._test_progress_windows[0].destroy.assert_called_once()  # type: ignore[attr-defined]

    def test_analysis_success_opens_report_window(self, parameter_editor_window: ParameterEditorWindow) -> None:
        # Arrange
        parameter_editor_window.ui.askopenfilename = MagicMock(return_value="/fake/log.bin")
        fake_summary = MagicMock()

        captured_targets: list = []

        def fake_thread(target: object, **_kwargs: object) -> MagicMock:
            captured_targets.append(target)
            t = MagicMock()
            t.is_alive.return_value = False
            return t

        with (
            patch(
                "ardupilot_methodic_configurator.frontend_tkinter_parameter_editor.threading.Thread",
                side_effect=fake_thread,
            ),
            patch(
                "ardupilot_methodic_configurator.frontend_tkinter_parameter_editor.LogAvailabilityReportWindow"
            ) as mock_report,
            patch(
                "ardupilot_methodic_configurator.frontend_tkinter_parameter_editor.UsagePopupWindow.should_display",
                return_value=False,
            ),
        ):
            log_data = _log_data()
            parameter_editor_window.ui.extract_log_data = MagicMock(return_value=log_data)
            parameter_editor_window.ui.analyze_log_data = MagicMock(return_value=fake_summary)
            parameter_editor_window.on_analyse_log_click()

            assert len(captured_targets) == 1
            captured_targets[0]()

            check_done = parameter_editor_window.root.after.call_args_list[-1].args[1]
            check_done()

        # Assert — report window opened with correct args
        mock_report.assert_called_once_with(
            parameter_editor_window.root,
            fake_summary,
            parameter_editor_window.parameter_editor.get_vehicle_directory(),
            is_fc_connected=True,
            upload_callback=parameter_editor_window.upload_selected_params,
            navigate_callback=parameter_editor_window._navigate_to_config_step,
            report=None,
        )
        mock_report.return_value.run.assert_not_called()
        parameter_editor_window._test_progress_windows[0].destroy.assert_called_once()  # type: ignore[attr-defined]
        parameter_editor_window.ui.show_error.assert_not_called()
        parameter_editor_window.ui.extract_log_data.assert_called_once()
        assert parameter_editor_window.ui.extract_log_data.call_args.args[0] == "/fake/log.bin"
        parameter_editor_window.ui.analyze_log_data.assert_called_once_with(
            log_data,
            project_vehicle_type="ArduPlane",
            project_firmware_version="4.5.5",
            vehicle_components={},
            configuration_steps={"project_step.param": {}},
            apm_doc={"LOG_BITMASK": {"fields": {"Bitmask": "9:Battery Monitor"}}},
            validate_project=False,
        )

    def test_analysis_progress_switches_to_determinate_mode(self, parameter_editor_window: ParameterEditorWindow) -> None:
        """The extraction progress callback should turn the scan window into a standard progress bar."""
        parameter_editor_window.ui.askopenfilename = MagicMock(return_value="/fake/log.bin")
        fake_summary = MagicMock()
        log_data = _log_data()
        captured_progress_callbacks: list = []

        def fake_extract(_filepath: str, progress_callback: Callable[[int, int], None] | None = None) -> LogData:
            captured_progress_callbacks.append(progress_callback)
            if progress_callback is not None:
                progress_callback(2, 10)
            return log_data

        captured_targets: list = []

        def fake_thread(target: object, **_kwargs: object) -> MagicMock:
            captured_targets.append(target)
            t = MagicMock()
            t.is_alive.return_value = False
            return t

        with (
            patch(
                "ardupilot_methodic_configurator.frontend_tkinter_parameter_editor.threading.Thread",
                side_effect=fake_thread,
            ),
            patch("ardupilot_methodic_configurator.frontend_tkinter_parameter_editor.LogAvailabilityReportWindow"),
            patch(
                "ardupilot_methodic_configurator.frontend_tkinter_parameter_editor.UsagePopupWindow.should_display",
                return_value=False,
            ),
        ):
            parameter_editor_window.ui.extract_log_data = MagicMock(side_effect=fake_extract)
            parameter_editor_window.ui.analyze_log_data = MagicMock(return_value=fake_summary)
            parameter_editor_window.on_analyse_log_click()
            captured_targets[0]()

            check_done = next(
                c.args[1] for c in reversed(parameter_editor_window.root.after.call_args_list) if c.args[0] == 100
            )
            check_done()

        progress = parameter_editor_window._test_progress_windows[0]  # type: ignore[attr-defined]
        progress.progress_bar.stop.assert_called_once()
        progress.progress_bar.configure.assert_any_call(mode="determinate")
        progress.update_progress_bar.assert_called_once_with(2, 10)
        assert captured_progress_callbacks[0] is not None

    def test_analysis_rejects_log_from_different_vehicle_type(self, parameter_editor_window: ParameterEditorWindow) -> None:
        """A log from a different vehicle type should stop before full log extraction."""
        parameter_editor_window.ui.askopenfilename = MagicMock(return_value="/fake/log.bin")
        parameter_editor_window.ui.ask_yesno = MagicMock(return_value=False)
        parameter_editor_window.parameter_editor.get_log_analysis_context_inputs.return_value = LogAnalysisInputs(
            project_vehicle_type="ArduCopter",
            project_firmware_version="4.5.5",
            vehicle_components={},
            configuration_steps={},
            apm_doc=None,
        )

        captured_targets: list = []

        def fake_thread(target: object, **_kwargs: object) -> MagicMock:
            captured_targets.append(target)
            t = MagicMock()
            t.is_alive.return_value = False
            return t

        with patch(
            "ardupilot_methodic_configurator.frontend_tkinter_parameter_editor.threading.Thread",
            side_effect=fake_thread,
        ):
            parameter_editor_window.on_analyse_log_click()
            captured_targets[0]()
            check_done = parameter_editor_window.root.after.call_args_list[-1].args[1]
            check_done()

        parameter_editor_window._test_progress_windows[0].destroy.assert_called_once()  # type: ignore[attr-defined]
        parameter_editor_window.ui.ask_yesno.assert_called_once()
        message = parameter_editor_window.ui.ask_yesno.call_args.args[1]
        assert "selected log is from ArduPlane" in message
        assert "currently open vehicle is ArduCopter" in message
        parameter_editor_window.ui.analyze_log_data.assert_not_called()

    def test_analysis_rejects_log_from_different_firmware_version(
        self, parameter_editor_window: ParameterEditorWindow
    ) -> None:
        """A log from a different firmware version should stop before full log extraction."""
        parameter_editor_window.ui.askopenfilename = MagicMock(return_value="/fake/log.bin")
        parameter_editor_window.ui.ask_yesno = MagicMock(return_value=False)
        parameter_editor_window.parameter_editor.get_log_analysis_context_inputs.return_value = LogAnalysisInputs(
            project_vehicle_type="ArduPlane",
            project_firmware_version="4.6.0",
            vehicle_components={},
            configuration_steps={},
            apm_doc=None,
        )

        captured_targets = []

        def fake_thread(target: object, **_kwargs: object) -> MagicMock:
            captured_targets.append(target)
            t = MagicMock()
            t.is_alive.return_value = False
            return t

        with patch(
            "ardupilot_methodic_configurator.frontend_tkinter_parameter_editor.threading.Thread",
            side_effect=fake_thread,
        ):
            parameter_editor_window.on_analyse_log_click()
            captured_targets[0]()
            check_done = parameter_editor_window.root.after.call_args_list[-1].args[1]
            check_done()

        parameter_editor_window._test_progress_windows[0].destroy.assert_called_once()  # type: ignore[attr-defined]
        parameter_editor_window.ui.ask_yesno.assert_called_once()
        message = parameter_editor_window.ui.ask_yesno.call_args.args[1]
        assert "selected log firmware version is 4.5.5" in message
        assert "currently open vehicle firmware version is 4.6.0" in message
        parameter_editor_window.ui.analyze_log_data.assert_not_called()

    def test_analysis_mismatch_loads_log_metadata_before_analysis(
        self, parameter_editor_window: ParameterEditorWindow
    ) -> None:
        """A user-approved mismatch should load log firmware metadata through UI services."""
        parameter_editor_window.ui.askopenfilename = MagicMock(return_value="/fake/log.bin")
        parameter_editor_window.ui.ask_yesno = MagicMock(return_value=True)
        parameter_editor_window.ui.extract_log_data = MagicMock(return_value=_log_data("ArduCopter", (4, 6, 3)))
        parameter_editor_window.ui.load_apm_doc = MagicMock(return_value={"LOG_BITMASK": {"fields": {"Bitmask": "9:Battery"}}})
        analyze_log_data = MagicMock(return_value=MagicMock())
        parameter_editor_window.ui.analyze_log_data = analyze_log_data
        parameter_editor_window.parameter_editor.get_vehicle_directory.return_value = "C:/vehicle"
        parameter_editor_window.parameter_editor.get_log_analysis_context_inputs = MagicMock(
            return_value=LogAnalysisInputs("ArduPlane", "4.5.5", {}, {}, None)
        )

        captured_targets = []

        def fake_thread(target: object, **_kwargs: object) -> MagicMock:
            captured_targets.append(target)
            t = MagicMock()
            t.is_alive.return_value = False
            return t

        with (
            patch(
                "ardupilot_methodic_configurator.frontend_tkinter_parameter_editor.threading.Thread",
                side_effect=fake_thread,
            ) as mock_thread,
            patch("ardupilot_methodic_configurator.frontend_tkinter_parameter_editor.LogAvailabilityReportWindow"),
            patch(
                "ardupilot_methodic_configurator.frontend_tkinter_parameter_editor.UsagePopupWindow.should_display",
                return_value=False,
            ),
        ):
            parameter_editor_window.on_analyse_log_click()
            captured_targets[0]()
            check_done = parameter_editor_window.root.after.call_args_list[-1].args[1]
            check_done()

        parameter_editor_window.ui.load_apm_doc.assert_called_once_with("C:/vehicle", "ArduCopter", "4.6.3")
        assert analyze_log_data.call_args.kwargs["apm_doc"] == {"LOG_BITMASK": {"fields": {"Bitmask": "9:Battery"}}}
        assert parameter_editor_window._test_progress_windows[0].destroy.call_count == 1  # type: ignore[attr-defined]
        assert parameter_editor_window._test_progress_windows[1].destroy.call_count == 1  # type: ignore[attr-defined]
        mock_thread.assert_called_once()

    def test_accepted_mismatch_with_unavailable_metadata_uses_numeric_modes(
        self, parameter_editor_window: ParameterEditorWindow
    ) -> None:
        """
        Keep the unrelated project's mode names out of the report.

        GIVEN: A Plane project with mode definitions and a Copter flight log
        WHEN: The user accepts the mismatch and the metadata download returns None
        THEN: The Copter analysis receives no mode definitions
        """
        window = parameter_editor_window
        inputs = LogAnalysisInputs("ArduPlane", "4.5.5", {}, {}, {"FLTMODE1": {"values": {0: "Manual"}}})
        window.parameter_editor.get_log_analysis_context_inputs = MagicMock(return_value=inputs)
        window.ui.ask_yesno = MagicMock(return_value=True)
        window.ui.load_apm_doc = MagicMock(return_value=None)

        resolved = window._resolve_log_analysis_inputs("ArduCopter", (4, 6, 3), inputs)

        assert resolved is not None
        assert resolved.apm_doc is None

    def test_analysis_mismatch_metadata_failure_destroys_each_progress_once(
        self, parameter_editor_window: ParameterEditorWindow
    ) -> None:
        """Metadata load failures should not double-destroy the replaced progress window."""
        parameter_editor_window.ui.askopenfilename = MagicMock(return_value="/fake/log.bin")
        parameter_editor_window.ui.ask_yesno = MagicMock(return_value=True)
        parameter_editor_window.ui.extract_log_data = MagicMock(return_value=_log_data("ArduCopter", (4, 6, 3)))
        parameter_editor_window.ui.load_apm_doc = MagicMock(side_effect=RuntimeError("metadata unavailable"))
        parameter_editor_window.parameter_editor.get_vehicle_directory.return_value = "C:/vehicle"
        parameter_editor_window.parameter_editor.get_log_analysis_context_inputs.return_value = LogAnalysisInputs(
            "ArduPlane", "4.5.5", {}, {}, None
        )

        captured_targets = []

        def fake_thread(target: object, **_kwargs: object) -> MagicMock:
            captured_targets.append(target)
            t = MagicMock()
            t.is_alive.return_value = False
            return t

        with patch(
            "ardupilot_methodic_configurator.frontend_tkinter_parameter_editor.threading.Thread",
            side_effect=fake_thread,
        ):
            parameter_editor_window.on_analyse_log_click()
            captured_targets[0]()
            check_done = parameter_editor_window.root.after.call_args_list[-1].args[1]
            check_done()

        assert parameter_editor_window._test_progress_windows[0].destroy.call_count == 1  # type: ignore[attr-defined]
        assert parameter_editor_window._test_progress_windows[1].destroy.call_count == 1  # type: ignore[attr-defined]
        parameter_editor_window.ui.show_error.assert_called_once()
        parameter_editor_window.ui.analyze_log_data.assert_not_called()


class TestTemperatureCalibrationWorkflows:
    """Ensure IMU temperature calibration callbacks stay healthy."""

    def test_user_runs_tempcal_workflow_with_progress_feedback(
        self, parameter_editor_window: ParameterEditorWindow, parameter_editor: MagicMock
    ) -> None:
        progress_window = MagicMock()
        progress_window.update_progress_bar_300_pct = MagicMock()
        progress_window.destroy = MagicMock()
        parameter_editor_window.ui.create_progress_window = MagicMock(return_value=progress_window)

        def fake_workflow(  # pylint: disable=too-many-arguments
            selected_file: str,
            *,
            ask_user_confirmation: Callable[[str, str], bool],
            select_file: Callable[[str, list[str]], str | None],
            show_warning: Callable[[str, str], None],
            show_error: Callable[[str, str], None],
            get_progress_callback: Callable[[], Callable | None],
            show_figures: Callable[[list], None],  # noqa: ARG001 # pylint: disable=unused-argument
        ) -> bool:
            assert selected_file == "01_initial.param"
            assert ask_user_confirmation is parameter_editor_window.ui.ask_yesno
            assert callable(select_file)
            assert show_warning is parameter_editor_window.ui.show_warning
            assert callable(show_error)
            callback = get_progress_callback()
            assert callback is not None
            callback(10)
            progress_window.update_progress_bar_300_pct.assert_called_once_with(10)
            return True

        parameter_editor.handle_imu_temperature_calibration_workflow.side_effect = fake_workflow

        parameter_editor_window._do_tempcal_imu("01_initial.param")

        parameter_editor_window.ui.create_progress_window.assert_called_once()
        parameter_editor_window.root.after.assert_called_once_with(100, progress_window.destroy)

    def test_progress_window_is_destroyed_later_by_the_event_loop(
        self, parameter_editor_window: ParameterEditorWindow, parameter_editor: MagicMock
    ) -> None:
        """
        The application survives closing the progress window after a long calibration.

        GIVEN: A calibration that blocked the event loop while showing progress
        WHEN: The workflow finishes
        THEN: The progress window is hidden and left for the event loop to destroy
        AND: The progress window does not destroy itself on reaching 100%
        """
        progress_window = MagicMock()
        parameter_editor_window.ui.create_progress_window = MagicMock(return_value=progress_window)

        def workflow(_selected_file: str, **callbacks) -> bool:
            callbacks["get_progress_callback"]()
            return True

        parameter_editor.handle_imu_temperature_calibration_workflow.side_effect = workflow

        parameter_editor_window._do_tempcal_imu("01_initial.param")

        assert progress_window.auto_close_on_complete is False
        progress_window.progress_window.withdraw.assert_called_once_with()
        progress_window.destroy.assert_not_called()
        parameter_editor_window.root.after.assert_called_once_with(100, progress_window.destroy)
        parameter_editor_window.root.update.assert_not_called()

    def test_progress_window_is_hidden_while_the_result_graphs_are_open(
        self, parameter_editor_window: ParameterEditorWindow, parameter_editor: MagicMock
    ) -> None:
        """
        A finished progress bar does not cover the result graphs.

        GIVEN: A calibration that shows its result graphs before returning
        WHEN: The progress reaches its end
        THEN: The progress window is hidden before the calibration returns
        """
        progress_window = MagicMock()
        parameter_editor_window.ui.create_progress_window = MagicMock(return_value=progress_window)

        def workflow(_selected_file: str, **callbacks) -> bool:
            report = callbacks["get_progress_callback"]()
            report(290)
            progress_window.progress_window.withdraw.assert_not_called()
            report(300)
            progress_window.progress_window.withdraw.assert_called_once_with()
            return True

        parameter_editor.handle_imu_temperature_calibration_workflow.side_effect = workflow

        parameter_editor_window._do_tempcal_imu("01_initial.param")

    def test_progress_window_cleanup_does_not_run_queued_clicks(
        self, parameter_editor_window: ParameterEditorWindow, parameter_editor: MagicMock
    ) -> None:
        """
        Closing the progress window does not handle clicks still waiting in the queue.

        GIVEN: A navigation click still queued when the calibration workflow returns
        WHEN: The progress window is cleaned up
        THEN: The click is not handled before the step change returns to the event loop
        AND: The progress window is destroyed afterwards
        """
        events = _FakeEventQueue()
        parameter_editor_window.root = events  # type: ignore[assignment]
        progress_window = MagicMock()
        parameter_editor_window.ui.create_progress_window = MagicMock(return_value=progress_window)
        clicks: list[str] = []

        def workflow(_selected_file: str, **callbacks) -> bool:
            callbacks["get_progress_callback"]()
            events.after(0, clicks.append, "skip")
            return True

        parameter_editor.handle_imu_temperature_calibration_workflow.side_effect = workflow

        parameter_editor_window._do_tempcal_imu("01_initial.param")

        assert not clicks
        progress_window.destroy.assert_not_called()
        events.run()
        assert clicks == ["skip"]
        progress_window.destroy.assert_called_once_with()

    def test_navigation_cannot_start_a_second_calibration(
        self, parameter_editor_window: ParameterEditorWindow, parameter_editor: MagicMock
    ) -> None:
        """
        A Tk event cannot re-enter calibration while progress is being reported.

        GIVEN: A calibration that is reporting its progress
        WHEN: A nested event tries to start a second calibration
        THEN: Only the first workflow runs and the navigation lock is released afterwards
        """
        first_window, second_window = MagicMock(), MagicMock()
        parameter_editor_window.ui.create_progress_window = MagicMock(side_effect=[first_window, second_window])
        calls: list[str] = []

        def workflow(selected_file: str, **callbacks) -> bool:
            callbacks["get_progress_callback"]()
            if not calls:
                calls.append(selected_file)
                assert parameter_editor_window.navigation_lock.locked
                parameter_editor_window._do_tempcal_imu("02_second.param")
            return True

        parameter_editor.handle_imu_temperature_calibration_workflow.side_effect = workflow

        parameter_editor_window._do_tempcal_imu("01_initial.param")

        scheduled = [call.args[1] for call in parameter_editor_window.root.after.call_args_list]
        assert first_window.destroy in scheduled
        assert second_window.destroy not in scheduled
        assert not parameter_editor_window.navigation_lock.locked

    def test_queued_file_selection_during_calibration_leaves_the_new_step_selected(
        self, parameter_editor_window: ParameterEditorWindow, parameter_editor: MagicMock
    ) -> None:
        """
        The editor and its file selector agree after a blocked navigation event.

        GIVEN: The user is entering a step that runs calibration
        WHEN: Calibration handles a queued attempt to select a different step
        THEN: Only the original step change completes and its file is shown in the selector
        """
        editor = parameter_editor_window
        combo = cast("MagicMock", editor.file_selection_combobox)
        parameter_editor.current_file = "00_previous.param"
        parameter_editor.get_plugin.return_value = None
        parameter_editor.get_instructions_popup.return_value = None
        selected = "01_initial.param"

        def set_file(filename: str) -> None:
            nonlocal selected
            selected = filename

        def report_progress(_filename: str, **_callbacks) -> bool:
            combo.set("02_other.param")
            editor.on_param_file_combobox_change(None)
            return True

        def change_step(filename: str, *_args, **callbacks) -> tuple[str, bool]:
            callbacks["handle_imu_temp_cal"](filename)
            parameter_editor.current_file = filename
            return filename, True

        combo.get.side_effect = lambda: selected
        combo.set.side_effect = set_file
        parameter_editor.handle_imu_temperature_calibration_workflow.side_effect = report_progress
        parameter_editor.handle_param_file_change_workflow.side_effect = change_step

        editor.on_param_file_combobox_change(None)

        parameter_editor.handle_param_file_change_workflow.assert_called_once()
        assert combo.get() == parameter_editor.current_file == "01_initial.param"

    def test_failed_calibration_canvas_closes_its_window(self, parameter_editor_window: ParameterEditorWindow) -> None:
        """
        Plot setup failure does not leave an empty window.

        GIVEN: A calibration figure whose canvas cannot be constructed
        WHEN: The editor tries to show the figure
        THEN: Its window is destroyed and the error reaches the caller
        """
        with (
            patch("tkinter.Toplevel") as toplevel,
            patch(f"{ParameterEditorWindow.__module__}.FigureCanvasTkAgg", side_effect=tk.TclError("canvas failed")),
            pytest.raises(tk.TclError, match="canvas failed"),
        ):
            parameter_editor_window._show_tempcal_figures([object()])
        toplevel.return_value.destroy.assert_called_once_with()

    def test_step_change_finishes_when_the_user_already_closed_the_progress_window(
        self, parameter_editor_window: ParameterEditorWindow, parameter_editor: MagicMock
    ) -> None:
        """
        Closing the progress window does not abort the step change.

        GIVEN: The user closed the progress window during the calibration
        WHEN: The calibration finishes
        THEN: The workflow completes without raising an error
        """
        progress_window = MagicMock()
        progress_window.progress_window.withdraw.side_effect = tk.TclError("bad window path name")
        parameter_editor_window.ui.create_progress_window = MagicMock(return_value=progress_window)

        def workflow(_selected_file: str, **callbacks) -> bool:
            callbacks["get_progress_callback"]()(300)
            return True

        parameter_editor.handle_imu_temperature_calibration_workflow.side_effect = workflow

        parameter_editor_window._do_tempcal_imu("01_initial.param")

        parameter_editor_window.root.after.assert_called_once_with(100, progress_window.destroy)

    def test_user_closes_tempcal_window_even_when_workflow_errors(
        self, parameter_editor_window: ParameterEditorWindow, parameter_editor: MagicMock
    ) -> None:
        progress_window = MagicMock()
        progress_window.update_progress_bar_300_pct = MagicMock()
        progress_window.destroy = MagicMock()
        parameter_editor_window.ui.create_progress_window = MagicMock(return_value=progress_window)

        def failing_workflow(  # pylint: disable=too-many-arguments
            selected_file: str,
            *,
            ask_user_confirmation: Callable[[str, str], bool],
            select_file: Callable[[str, list[str]], str | None],
            show_warning: Callable[[str, str], None],
            show_error: Callable[[str, str], None],
            get_progress_callback: Callable[[], Callable | None],
            show_figures: Callable[[list], None],  # noqa: ARG001 # pylint: disable=unused-argument
        ) -> bool:
            assert selected_file == "01_initial.param"
            assert ask_user_confirmation is parameter_editor_window.ui.ask_yesno
            assert callable(select_file)
            assert show_warning is parameter_editor_window.ui.show_warning
            assert callable(show_error)
            callback = get_progress_callback()
            assert callback is not None
            callback(1)
            msg = "boom"
            raise RuntimeError(msg)

        parameter_editor.handle_imu_temperature_calibration_workflow.side_effect = failing_workflow

        with pytest.raises(RuntimeError):
            parameter_editor_window._do_tempcal_imu("01_initial.param")

        parameter_editor_window.root.after.assert_called_once_with(100, progress_window.destroy)
        assert not parameter_editor_window.navigation_lock.locked


class TestFileUploadHelpers:
    """Validate upload helper plumbing."""

    def test_user_triggers_upload_progress_feedback(
        self, parameter_editor_window: ParameterEditorWindow, parameter_editor: MagicMock
    ) -> None:
        progress_window = MagicMock()
        progress_window.update_progress_bar = MagicMock()
        progress_window.destroy = MagicMock()
        parameter_editor_window.ui.create_progress_window = MagicMock(return_value=progress_window)

        def fake_upload(
            selected_file: str,
            *,
            ask_confirmation: Callable[[str, str], bool],
            show_error: Callable[[str, str], None],
            show_warning: Callable[[str, str], None],
            get_progress_callback: Callable[[], Callable | None],
            **_execution: object,
        ) -> bool:
            assert selected_file == "01_initial.param"
            assert callable(ask_confirmation)
            assert callable(show_error)
            assert show_warning is parameter_editor_window.ui.show_warning
            callback = get_progress_callback()
            assert callback is not None
            callback(5, 10)
            snapshot = progress_window.update_transfer_progress.call_args.args[0]
            assert snapshot.transferred_bytes == 5
            assert snapshot.total_bytes == 10
            assert snapshot.direction.name == "UPLOAD"
            return True

        parameter_editor.should_upload_file_to_fc_workflow.side_effect = fake_upload

        assert parameter_editor_window._should_upload_file_to_fc("01_initial.param") is True

        parameter_editor_window.ui.create_progress_window.assert_called_once()
        progress_window.destroy.assert_called_once()
        assert parameter_editor_window.file_upload_progress_window is None

    def test_user_still_cleans_upload_progress_window_on_error(
        self, parameter_editor_window: ParameterEditorWindow, parameter_editor: MagicMock
    ) -> None:
        progress_window = MagicMock()
        progress_window.update_progress_bar = MagicMock()
        progress_window.destroy = MagicMock()
        parameter_editor_window.ui.create_progress_window = MagicMock(return_value=progress_window)
        parameter_editor_window.ui.ask_retry_cancel = MagicMock(return_value=False)

        def failing_upload(
            selected_file: str,
            *,
            ask_confirmation: Callable[[str, str], bool],
            show_error: Callable[[str, str], None],
            show_warning: Callable[[str, str], None],
            get_progress_callback: Callable[[], Callable | None],
            **_execution: object,
        ) -> None:
            assert selected_file == "01_initial.param"
            assert callable(ask_confirmation)
            assert callable(show_error)
            assert show_warning is parameter_editor_window.ui.show_warning
            callback = get_progress_callback()
            assert callback is not None
            callback(1, 2)
            msg = "boom"
            raise RuntimeError(msg)

        parameter_editor.should_upload_file_to_fc_workflow.side_effect = failing_upload

        assert parameter_editor_window._should_upload_file_to_fc("01_initial.param") is False

        parameter_editor_window.ui.ask_retry_cancel.assert_called_once()
        parameter_editor_window.ui.show_error.assert_not_called()
        progress_window.destroy.assert_called_once()
        assert parameter_editor_window.file_upload_progress_window is None

    def test_user_can_retry_file_upload_after_reported_failure(
        self, parameter_editor_window: ParameterEditorWindow, parameter_editor: MagicMock
    ) -> None:
        first_progress_window = MagicMock(update_progress_bar=MagicMock(), destroy=MagicMock())
        second_progress_window = MagicMock(update_progress_bar=MagicMock(), destroy=MagicMock())
        parameter_editor_window.ui.create_progress_window = MagicMock(
            side_effect=[first_progress_window, second_progress_window]
        )
        parameter_editor_window.ui.ask_retry_cancel = MagicMock(return_value=True)
        parameter_editor.should_upload_file_to_fc_workflow.side_effect = [False, True]

        assert parameter_editor_window._should_upload_file_to_fc("01_initial.param") is True

        assert parameter_editor.should_upload_file_to_fc_workflow.call_count == 2
        parameter_editor_window.ui.ask_retry_cancel.assert_called_once()
        first_progress_window.destroy.assert_not_called()  # No progress callback was requested on this attempt.
        second_progress_window.destroy.assert_not_called()  # No progress callback was requested on this attempt.
        assert parameter_editor_window.file_upload_progress_window is None


class TestProgressBarUpdates:
    """Cover per-file progress tracking."""

    def test_user_updates_stage_progress_bar(self, parameter_editor_window: ParameterEditorWindow) -> None:
        param_editor_mock = cast("MagicMock", parameter_editor_window.parameter_editor)
        param_editor_mock.configuration_phases.return_value = True

        parameter_editor_window._update_progress_bar_from_file("05_stage.param")

        stage_bar = cast("MagicMock", parameter_editor_window.stage_progress_bar)
        stage_bar.update_progress.assert_called_once_with(5)

    def test_user_gets_feedback_when_filename_prefix_missing_digits(
        self, parameter_editor_window: ParameterEditorWindow
    ) -> None:
        param_editor_mock = cast("MagicMock", parameter_editor_window.parameter_editor)
        param_editor_mock.configuration_phases.return_value = True

        with patch("ardupilot_methodic_configurator.frontend_tkinter_parameter_editor.logging_error") as mock_error:
            parameter_editor_window._update_progress_bar_from_file("XX_invalid.param")

        mock_error.assert_called_once()


class TestParameterDownloads:
    """Exercise FC parameter download flows."""

    @pytest.mark.parametrize("worker_download", [False, True], ids=["synchronous", "sequoia-worker"])
    @pytest.mark.parametrize("fails", [False, True], ids=["success", "failure"])
    def test_calibration_readback_keeps_controls_locked_until_completion(
        self,
        parameter_editor_window: ParameterEditorWindow,
        root: tk.Tk,
        monkeypatch: pytest.MonkeyPatch,
        worker_download: bool,
        fails: bool,
    ) -> None:
        """
        Calibration readback yields telemetry without releasing calibration ownership.

        GIVEN: Full accelerometer calibration has completed with navigation locked
        WHEN: Its parameter readback reports progress and succeeds or raises
        THEN: Calibration and upload remain blocked until readback and result handling finish
        """
        editor = parameter_editor_window
        editor.root = root
        model = MagicMock(spec=AccelerometerCalibrationDataModel)
        model.start_full_calibration.return_value = (True, "Started")
        view = AccelerometerCalibrationView(ttk.Frame(root), model, editor)
        editor.current_plugin_view = view
        backend = cast("MagicMock", editor.parameter_editor)
        backend.fc_parameters = {}
        progress_window = MagicMock()
        editor.ui.create_progress_window = MagicMock(return_value=progress_window)
        monkeypatch.setattr(parameter_editor_module, "is_macos_sequoia_or_older", lambda: worker_download)
        monkeypatch.setattr(tk.Misc, "update", lambda _self: None)
        monkeypatch.setattr(tk.Misc, "update_idletasks", lambda _self: None)

        def check_locked(*_args: object) -> None:
            assert editor.navigation_lock.locked
            assert view._simple_btn.instate(["disabled"])
            assert view._full_btn.instate(["disabled"])
            assert editor.upload_selected_params({"TEST": 1.0}) is False

        def check_paused(*args: object) -> None:
            check_locked(*args)
            assert view._imu_poll_job is None

        progress_window.update_progress_bar.side_effect = check_paused
        progress_window.destroy.side_effect = check_paused

        def download(get_progress: Callable[[], Callable], *, response_timeout: float | None) -> tuple[dict, dict]:
            assert response_timeout is None
            get_progress()(1, 2)
            if fails:
                message = "Calibration readback failed"
                raise OSError(message)
            return {"TEST": 1.0}, {}

        backend.download_flight_controller_parameters.side_effect = download
        try:
            view._on_start_full_calibration()
            with (
                pytest.raises(OSError, match="Calibration readback failed") if fails else nullcontext(),
                patch(
                    "ardupilot_methodic_configurator.plugins.frontend_tkinter_accelerometer_calibration.showinfo",
                    side_effect=check_locked,
                ) as show_result,
            ):
                view._end_full_calibration(success=True)

            assert show_result.call_count == (0 if fails else 1)
            progress_window.update_progress_bar.assert_called_once_with(1, 2)
            progress_window.destroy.assert_called_once()
            backend.upload_selected_params_workflow.assert_not_called()
            assert not editor.navigation_lock.locked
            assert view._simple_btn.instate(["!disabled"])
            assert view._full_btn.instate(["!disabled"])
            assert view._imu_poll_job is not None
        finally:
            view.master.destroy()

    @pytest.mark.parametrize("worker_download", [False, True], ids=["synchronous", "sequoia-worker"])
    @pytest.mark.parametrize("fails", [False, True], ids=["success", "failure"])
    def test_parameter_download_pauses_plugin_reception_until_cleanup(
        self,
        parameter_editor_window: ParameterEditorWindow,
        root: tk.Tk,
        monkeypatch: pytest.MonkeyPatch,
        worker_download: bool,
        fails: bool,
    ) -> None:
        """
        Preserve parameter replies while downloading with a telemetry plugin active.

        GIVEN: A plugin owns MAVLink reception and a parameter download is requested
        WHEN: The download reports progress, then succeeds or fails
        THEN: Plugin reception stays paused through progress cleanup and resumes on Tk
        """
        editor = parameter_editor_window
        editor.root = root
        ui_thread = get_ident()
        paused = Event()
        plugin = MagicMock(spec=["on_suspend", "on_resume"])

        def suspend(reason: PluginPauseReason) -> None:
            assert get_ident() == ui_thread
            assert reason is PluginPauseReason.EXCLUSIVE_OPERATION
            paused.set()

        def resume() -> None:
            assert get_ident() == ui_thread
            paused.clear()

        plugin.on_suspend.side_effect = suspend
        plugin.on_resume.side_effect = resume
        editor.current_plugin_view = plugin
        progress_window = MagicMock()
        progress_window.destroy.side_effect = lambda: paused.is_set() or pytest.fail("Plugin resumed before cleanup")
        editor.ui.create_progress_window = MagicMock(return_value=progress_window)
        monkeypatch.setattr(parameter_editor_module, "is_macos_sequoia_or_older", lambda: worker_download)
        monkeypatch.setattr(tk.Misc, "update", lambda _self: None)
        monkeypatch.setattr(tk.Misc, "update_idletasks", lambda _self: None)

        def download(get_progress: Callable[[], Callable], *, response_timeout: float | None) -> tuple[dict, dict]:
            assert paused.is_set(), "Plugin reception would consume parameter replies"
            assert (get_ident() != ui_thread) == worker_download
            assert response_timeout == 5.0
            get_progress()(1, 2)
            if fails:
                message = "Parameter download failed"
                raise RuntimeError(message)
            return {"TEST": 1.0}, {}

        cast("MagicMock", editor.parameter_editor).download_flight_controller_parameters.side_effect = download

        if fails:
            with pytest.raises(RuntimeError, match="Parameter download failed"):
                editor.download_flight_controller_parameters(redownload=True, response_timeout=5.0)
        else:
            assert editor.download_flight_controller_parameters(redownload=True, response_timeout=5.0) == ({"TEST": 1.0}, {})

        plugin.on_suspend.assert_called_once()
        plugin.on_resume.assert_called_once()
        assert not paused.is_set()
        progress_window.destroy.assert_called_once()
        assert editor._param_download_progress_window is None

    def test_user_downloads_parameters_with_progress_window(self, parameter_editor_window: ParameterEditorWindow) -> None:
        progress_window = MagicMock()
        progress_window.update_progress_bar = MagicMock()
        progress_window.destroy = MagicMock()
        parameter_editor_window.ui.create_progress_window = MagicMock(return_value=progress_window)
        parameter_editor_window.on_param_file_combobox_change = MagicMock()

        parameter_editor_window.download_flight_controller_parameters()

        parameter_editor_window.ui.create_progress_window.assert_called_once()
        progress_window.destroy.assert_called_once()
        parameter_editor_window.on_param_file_combobox_change.assert_called_once_with(None, forced=True)
        assert parameter_editor_window._param_download_progress_window is None

    def test_user_skips_table_refresh_on_redownload(self, parameter_editor_window: ParameterEditorWindow) -> None:
        parameter_editor_window.ui.create_progress_window = MagicMock()
        parameter_editor_window.on_param_file_combobox_change = MagicMock()

        parameter_editor_window.download_flight_controller_parameters(redownload=True)

        parameter_editor_window.on_param_file_combobox_change.assert_not_called()


class TestUploadSelectedParameters:
    """Cover progress-window lifecycle when uploading parameters."""

    def test_user_sees_progress_while_resetting_all_parameters_to_defaults(
        self, parameter_editor_window: ParameterEditorWindow
    ) -> None:
        reset_reconnect_progress_window = MagicMock()
        reset_reconnect_progress_window.update_progress_bar_with_message = MagicMock()
        download_progress_window = MagicMock()
        parameter_editor_window.ui.create_progress_window = MagicMock(
            side_effect=[reset_reconnect_progress_window, download_progress_window]
        )
        download_callback: Callable[[], Callable | None] | None = None

        def reset_and_download(*args: object) -> bool:
            nonlocal download_callback
            progress_callback = cast("Callable[[int, int], None]", args[1])
            download_callback = cast("Callable[[], Callable | None]", args[2])
            download_progress = download_callback()
            assert download_progress is not None
            download_progress(3, 4)
            progress_callback(10, 100)
            progress_callback(30, 100)
            progress_callback(90, 100)
            progress_callback(100, 100)
            return True

        parameter_editor_window.parameter_editor.reset_all_parameters_to_default.side_effect = reset_and_download
        parameter_editor_window.repopulate_parameter_table = MagicMock()

        result = parameter_editor_window.reset_all_parameters_to_default()

        assert result is True
        parameter_editor_window.ui.create_progress_window.assert_any_call(
            parameter_editor_window.root,
            "Restarting Flight Controller",
            "Reset command sent",
            True,  # noqa: FBT003
            auto_close_on_complete=False,
        )
        parameter_editor_window.ui.create_progress_window.assert_any_call(
            parameter_editor_window.root,
            "Re-downloading FC parameters",
            "Downloaded {} of {} parameters",
            False,  # noqa: FBT003
        )
        reset_reconnect_progress_window.update_progress_bar_with_message.assert_has_calls(
            [
                mock_call(10, 100, "Reset command sent"),
                mock_call(30, 100, "Reconnecting to flight controller"),
                mock_call(90, 100, "Retrieving flight controller information"),
                mock_call(100, 100, "Flight Controller connected"),
            ]
        )
        reset_reconnect_progress_window.destroy.assert_called_once_with()
        download_progress_window.destroy.assert_called_once_with()
        reset_call = parameter_editor_window.parameter_editor.reset_all_parameters_to_default.call_args
        assert callable(reset_call.args[0])
        assert callable(reset_call.args[1])
        assert reset_call.args[2] is download_callback
        parameter_editor_window.repopulate_parameter_table.assert_called_once_with()

    def test_user_sees_reset_and_download_progress_windows(self, parameter_editor_window: ParameterEditorWindow) -> None:
        reset_reconnect_window = MagicMock()
        reset_reconnect_window.update_progress_bar_with_message = MagicMock()
        reset_reconnect_window.destroy = MagicMock()
        download_window = MagicMock()
        download_window.update_progress_bar = MagicMock()
        download_window.destroy = MagicMock()
        upload_window = MagicMock()
        upload_window.update_progress_bar = MagicMock()
        upload_window.destroy = MagicMock()

        def fake_progress_window(_parent: object, title: str, *_args: object, **_kwargs: object) -> MagicMock:
            if "Restarting" in title:
                return reset_reconnect_window
            if "Uploading" in title:
                return upload_window
            return download_window

        parameter_editor_window.ui.create_progress_window = MagicMock(side_effect=fake_progress_window)

        param_editor_mock = cast("MagicMock", parameter_editor_window.parameter_editor)

        def fake_upload_workflow(  # pylint: disable=too-many-arguments
            selected_params: dict,
            *,
            ask_confirmation: Callable[[str, str], bool],
            ask_retry_cancel: Callable[[str, str], bool],
            show_error: Callable[[str, str], None],
            get_upload_progress_callback: Callable[[], Callable | None],
            get_connection_progress_callback: Callable[[], Callable | None],
            get_download_progress_callback: Callable[[], Callable | None],
        ) -> None:
            assert selected_params == {"ROLL_P": 0.12}
            assert callable(ask_confirmation)
            assert callable(ask_retry_cancel)
            assert callable(show_error)
            upload_cb = get_upload_progress_callback()
            connection_cb = get_connection_progress_callback()
            download_cb = get_download_progress_callback()
            assert upload_cb is not None
            assert connection_cb is not None
            assert download_cb is not None
            upload_cb(0, 1)
            connection_cb(10, 100)
            connection_cb(30, 100)
            connection_cb(50, 100)
            connection_cb(70, 100)
            connection_cb(90, 100)
            connection_cb(100, 100)
            download_cb(3, 4)

        param_editor_mock.upload_selected_params_workflow.side_effect = fake_upload_workflow

        parameter_editor_window.upload_selected_params({"ROLL_P": 0.12})

        upload_window.destroy.assert_called_once()
        reset_reconnect_window.update_progress_bar_with_message.assert_has_calls(
            [
                mock_call(10, 100, "Reset command sent"),
                mock_call(30, 100, "Reconnecting to flight controller"),
                mock_call(50, 100, "Reconnecting to flight controller"),
                mock_call(70, 100, "Reconnecting to flight controller"),
                mock_call(90, 100, "Retrieving flight controller information"),
                mock_call(100, 100, "Flight Controller connected"),
            ]
        )
        reset_reconnect_window.destroy.assert_called_once()
        download_window.destroy.assert_called_once()
        assert parameter_editor_window._reset_progress_window is None
        assert parameter_editor_window._param_download_progress_window_upload is None

    def test_user_still_cleans_upload_windows_on_failure(self, parameter_editor_window: ParameterEditorWindow) -> None:
        upload_window = MagicMock()
        upload_window.update_progress_bar = MagicMock()
        upload_window.destroy = MagicMock()
        reset_reconnect_window = MagicMock()
        reset_reconnect_window.update_progress_bar_with_message = MagicMock()
        reset_reconnect_window.destroy = MagicMock()
        download_window = MagicMock()
        download_window.update_progress_bar = MagicMock()
        download_window.destroy = MagicMock()

        parameter_editor_window.ui.create_progress_window = MagicMock(
            side_effect=[upload_window, reset_reconnect_window, download_window]
        )
        param_editor_mock = cast("MagicMock", parameter_editor_window.parameter_editor)

        def failing_workflow(  # pylint: disable=too-many-arguments
            selected_params: dict,
            *,
            ask_confirmation: Callable[[str, str], bool],
            ask_retry_cancel: Callable[[str, str], bool],
            show_error: Callable[[str, str], None],
            get_upload_progress_callback: Callable[[], Callable | None],
            get_connection_progress_callback: Callable[[], Callable | None],
            get_download_progress_callback: Callable[[], Callable | None],
        ) -> None:
            assert selected_params == {}
            assert callable(ask_confirmation)
            assert callable(ask_retry_cancel)
            assert callable(show_error)
            upload_cb = get_upload_progress_callback()
            connection_cb = get_connection_progress_callback()
            download_cb = get_download_progress_callback()
            assert upload_cb is not None
            assert connection_cb is not None
            assert download_cb is not None
            upload_cb(0, 0)
            connection_cb(10, 100)
            connection_cb(30, 100)
            download_cb(3, 3)
            msg = "boom"
            raise RuntimeError(msg)

        param_editor_mock.upload_selected_params_workflow.side_effect = failing_workflow

        assert parameter_editor_window.upload_selected_params({}) is False

        parameter_editor_window.ui.show_error.assert_called_once()
        upload_window.destroy.assert_called_once()
        reset_reconnect_window.destroy.assert_called_once()
        download_window.destroy.assert_called_once()
        assert parameter_editor_window._reset_progress_window is None
        assert parameter_editor_window._param_download_progress_window_upload is None


GNSS_RENAME_STEP = {"rename_connection": "vehicle_components['GNSS']['Type']"}


def _install_connection_model(  # pylint: disable=too-many-arguments
    window: ParameterEditorWindow,
    rows: dict[str, float],
    *,
    fc_parameters: dict[str, float],
    connection: str | None = "SERIAL3",
    doc_dict: dict | None = None,
    step: dict | None = None,
) -> tuple[ParameterEditor, dict]:
    """Install a real ParameterEditor whose step rows follow the GNSS connection, and return it with the live components."""
    filename = "01_initial.param"
    components: dict = {"GNSS": {} if connection is None else {"Type": connection}}
    filesystem = MagicMock()
    filesystem.file_parameters = {
        filename: ParDict({name: Par(value, "GPS" if name.endswith("_PROTOCOL") else "") for name, value in rows.items()})
    }
    filesystem.configuration_steps = {filename: GNSS_RENAME_STEP if step is None else step}
    filesystem.forced_parameters = {}
    filesystem.derived_parameters = {}
    filesystem.doc_dict = doc_dict or {}
    filesystem.param_default_dict = {}
    filesystem.get_eval_variables.return_value = {}
    filesystem.compute_forced_and_derived_parameters.return_value = ("", "")
    filesystem.get_plugin.return_value = None
    filesystem.get_instructions_popup.return_value = None
    filesystem.vehicle_components_fs.data = {"Components": components}
    flight_controller = MagicMock()
    flight_controller.fc_parameters = dict(fc_parameters)
    model = ParameterEditor(filename, flight_controller, filesystem)
    model._config_step_processor.variables = {"vehicle_components": components}  # pylint: disable=protected-access
    model.rebuild_current_step_parameters()
    window.parameter_editor = model
    window.inline_component_editor = MagicMock()
    window._inline_component_name = "GNSS Receiver"  # pylint: disable=protected-access
    return model, components


def _propose_connection(window: ParameterEditorWindow, components: dict[str, dict]) -> None:
    """Make the inline editor report the proposed components and run the change handler once."""
    cast("MagicMock", window.inline_component_editor).get_component_data.return_value = {"Components": components}
    window._on_component_data_changed()  # pylint: disable=protected-access


def _answers(window: ParameterEditorWindow, answers: Sequence[bool] = ()) -> MagicMock:
    """Script the yes/no dialogs in the order they are asked."""
    ask = cast("MagicMock", window.ui.ask_yesno)
    ask.reset_mock()
    ask.side_effect = list(answers)
    return ask


SERIAL3_ROWS = {"SERIAL3_BAUD": 57.0, "SERIAL3_PROTOCOL": 5.0}
SERIAL_FC = {"SERIAL3_BAUD": 57.0, "SERIAL3_PROTOCOL": 5.0, "SERIAL4_BAUD": 57.0, "SERIAL4_PROTOCOL": -1.0}


class TestInlineConnectionChange:
    """Confirm connection changes made in the inline component editor before they rename parameters."""

    @pytest.fixture(autouse=True)
    def _isolate_window(self, parameter_editor_window: ParameterEditorWindow) -> Iterator[None]:
        with (
            patch.object(parameter_editor_window, "_update_plugin_layout"),
            patch.object(parameter_editor_window, "repopulate_parameter_table"),
            patch.object(parameter_editor_window, "_update_inline_component_editor") as restore_editor,
        ):
            self.restore_editor = restore_editor  # pylint: disable=attribute-defined-outside-init
            yield

    @pytest.mark.parametrize("disable_old_port", [True, False])
    def test_user_is_warned_when_the_kept_old_port_stays_the_first_rangefinder_port(
        self, parameter_editor_window: ParameterEditorWindow, disable_old_port: bool
    ) -> None:
        """
        Keeping the old rangefinder port shows that ArduPilot would still use it.

        GIVEN: A rangefinder on SERIAL3
        WHEN: The user moves it to SERIAL4 and answers whether to disable SERIAL3
        THEN: Only keeping SERIAL3 shows the warning
        """
        window = parameter_editor_window
        model, components = _install_connection_model(
            window,
            {"SERIAL3_PROTOCOL": 9.0},
            fc_parameters={"SERIAL3_PROTOCOL": 9.0, "SERIAL4_PROTOCOL": -1.0},
            step={"rename_connection": "vehicle_components['Rangefinder']['FC Connection']['Type']"},
        )
        cast("MagicMock", model._local_filesystem).get_component.return_value = "Rangefinder"  # pylint: disable=protected-access
        components["Rangefinder"] = {"FC Connection": {"Type": "SERIAL3", "Protocol": "NMEA"}}
        model.rebuild_current_step_parameters()
        _answers(window, [True, disable_old_port])
        show_info = cast("MagicMock", window.ui.show_info)
        show_info.reset_mock()

        _propose_connection(window, {"Rangefinder": {"FC Connection": {"Type": "SERIAL4", "Protocol": "NMEA"}}})

        warnings = [call for call in show_info.call_args_list if call.args[0] == "Rangefinder Configuration Warning"]
        assert len(warnings) == (0 if disable_old_port else 1)

    @pytest.mark.parametrize("destination", ["SERIAL4", "None"])
    def test_user_can_keep_the_previous_protocol_even_when_other_components_use_the_port(
        self, parameter_editor_window: ParameterEditorWindow, destination: str
    ) -> None:
        """
        Let the user decide whether to disable the previous port.

        GIVEN: The current step has a saved serial protocol and the RC receiver uses the same port
        WHEN: The user moves to another serial port or selects no connection
        THEN: Declining to disable the old port keeps its protocol in this step.
        """
        window = parameter_editor_window
        model, components = _install_connection_model(window, SERIAL3_ROWS, fc_parameters=SERIAL_FC)
        components["RC Receiver"] = {"FC Connection": {"Type": "SERIAL3", "Protocol": "All"}}
        components["Video Transmitter"] = {"FC Connection": {"Type": "SERIAL3", "Protocol": "SmartAudio"}}
        asks = ["Change connection?"] if destination == "SERIAL4" else []
        ask = _answers(window, [True] * len(asks) + [False])

        _propose_connection(window, {**components, "GNSS": {"Type": destination}})

        assert [call.args[0] for call in ask.call_args_list] == [*asks, "Disable previous serial port?"]
        cast("MagicMock", window.ui.show_warning).assert_not_called()
        saved = model.get_parameters_as_par_dict()
        assert saved["SERIAL3_PROTOCOL"].value == 5.0
        if destination == "SERIAL4":
            assert saved["SERIAL4_PROTOCOL"].value == 5.0

    def test_user_accepts_the_rename_and_disables_the_old_serial_port(
        self, parameter_editor_window: ParameterEditorWindow
    ) -> None:
        """
        Apply a confirmed serial change that also disables the previous port.

        GIVEN: A GNSS step whose SERIAL3 rows exist and the firmware knows both ports
        WHEN: The user changes the connection to SERIAL4 and answers yes to renaming and to disabling SERIAL3
        THEN: The rows move to SERIAL4, SERIAL3_PROTOCOL is staged as -1 for upload, and the rename is not cancelled.
        """
        window = parameter_editor_window
        model, components = _install_connection_model(window, SERIAL3_ROWS, fc_parameters=SERIAL_FC)
        ask = _answers(window, [True, True])

        _propose_connection(window, {"GNSS": {"Type": "SERIAL4"}})

        assert [call.args[0] for call in ask.call_args_list] == ["Change connection?", "Disable previous serial port?"]
        assert "from SERIAL3 to SERIAL4" in ask.call_args_list[0].args[1]
        assert "Set SERIAL3_PROTOCOL to -1 (disabled)?" in ask.call_args_list[1].args[1]
        assert components == {"GNSS": {"Type": "SERIAL4"}}
        rows = model.current_step_parameters
        assert set(rows) == {"SERIAL4_BAUD", "SERIAL4_PROTOCOL", "SERIAL3_PROTOCOL"}
        assert rows["SERIAL4_PROTOCOL"].get_new_value() == 5.0
        assert rows["SERIAL3_PROTOCOL"].get_new_value() == -1.0
        assert rows["SERIAL3_PROTOCOL"].change_reason == "Disable the previously selected serial connection"
        assert rows["SERIAL3_PROTOCOL"].is_dirty
        assert "SERIAL3_PROTOCOL" in model.get_different_parameters()
        cast("MagicMock", window.ui.show_warning).assert_not_called()
        cast("MagicMock", window.root.after_idle).assert_not_called()
        assert window._updating_inline_editor is False

    def test_staged_serial_disable_survives_later_rebuilds(self, parameter_editor_window: ParameterEditorWindow) -> None:
        """GIVEN a staged SERIAL3 disable, WHEN the step is rebuilt or the connection changes again, THEN it is kept."""
        window = parameter_editor_window
        model, _ = _install_connection_model(window, SERIAL3_ROWS, fc_parameters=SERIAL_FC)
        _answers(window, [True, True])
        _propose_connection(window, {"GNSS": {"Type": "SERIAL4"}})

        model.rebuild_current_step_parameters()
        assert model.current_step_parameters["SERIAL3_PROTOCOL"].get_new_value() == -1.0
        assert model.current_step_parameters["SERIAL4_PROTOCOL"].get_new_value() == 5.0

        _answers(window, [True])
        _propose_connection(window, {"GNSS": {"Type": "SERIAL4"}, "Extra": {}})
        assert model.current_step_parameters["SERIAL3_PROTOCOL"].get_new_value() == -1.0
        assert model.current_step_parameters["SERIAL3_PROTOCOL"].is_dirty

    def test_user_keeps_the_old_serial_assignment(self, parameter_editor_window: ParameterEditorWindow) -> None:
        """
        Keep the previous port as it was when the user declines to disable it.

        GIVEN: A step with SERIAL3_PROTOCOL set to 5 with a reason
        WHEN: The user accepts the rename to SERIAL4 and answers no to disabling SERIAL3
        THEN: SERIAL3_PROTOCOL is retained with its value and reason, and SERIAL4 receives the renamed values.
        """
        window = parameter_editor_window
        model, _ = _install_connection_model(window, SERIAL3_ROWS, fc_parameters=SERIAL_FC)
        _answers(window, [True, False])

        _propose_connection(window, {"GNSS": {"Type": "SERIAL4"}})

        old_row = model.current_step_parameters["SERIAL3_PROTOCOL"]
        assert old_row.get_new_value() == 5.0
        assert old_row.change_reason == "GPS"
        assert model.current_step_parameters["SERIAL4_PROTOCOL"].get_new_value() == 5.0

    def test_user_declines_the_rename_and_the_inline_editor_is_restored(
        self, parameter_editor_window: ParameterEditorWindow
    ) -> None:
        """
        Cancel the whole change when the rename is refused.

        GIVEN: A step with SERIAL3 rows
        WHEN: The user answers no to renaming them to SERIAL4
        THEN: The model keeps its components and rows, no serial question is asked, and the widgets are rebuilt from the model.
        """
        window = parameter_editor_window
        model, components = _install_connection_model(window, SERIAL3_ROWS, fc_parameters=SERIAL_FC)
        ask = _answers(window, [False])
        rows_before = dict(model.current_step_parameters)

        with patch.object(model, "update_vehicle_components", wraps=model.update_vehicle_components) as update:
            _propose_connection(window, {"GNSS": {"Type": "SERIAL4"}})

        update.assert_not_called()
        assert ask.call_count == 1
        assert components == {"GNSS": {"Type": "SERIAL3"}}
        assert model.current_step_parameters == rows_before
        self.restore_editor.assert_not_called()
        cast("MagicMock", window.root.after_idle).call_args.args[0]()
        self.restore_editor.assert_called_once_with("GNSS Receiver")
        assert window._updating_inline_editor is False

    def test_restoring_the_inline_editor_is_skipped_after_the_user_moved_on(
        self, parameter_editor_window: ParameterEditorWindow
    ) -> None:
        """GIVEN a cancelled change, WHEN another editor is shown before the idle callback runs, THEN it is left alone."""
        window = parameter_editor_window
        _install_connection_model(window, SERIAL3_ROWS, fc_parameters=SERIAL_FC)
        _answers(window, [False])
        _propose_connection(window, {"GNSS": {"Type": "SERIAL4"}})

        window.inline_component_editor = MagicMock()
        cast("MagicMock", window.root.after_idle).call_args.args[0]()

        self.restore_editor.assert_not_called()

    def test_restoring_the_inline_editor_is_skipped_after_the_step_changed(
        self, parameter_editor_window: ParameterEditorWindow
    ) -> None:
        """GIVEN a cancelled change, WHEN another step is current before the idle callback runs, THEN nothing is restored."""
        window = parameter_editor_window
        model, _ = _install_connection_model(window, SERIAL3_ROWS, fc_parameters=SERIAL_FC)
        _answers(window, [False])
        _propose_connection(window, {"GNSS": {"Type": "SERIAL4"}})

        model.current_file = "02_other.param"
        cast("MagicMock", window.root.after_idle).call_args.args[0]()

        self.restore_editor.assert_not_called()

    def test_unknown_previous_connection_blocks_a_change_that_would_rename_rows(
        self, parameter_editor_window: ParameterEditorWindow
    ) -> None:
        """
        Refuse to rename rows when the previous connection is unknown.

        GIVEN: Saved SERIAL3 rows and a component without a configured connection
        WHEN: The user selects SERIAL4
        THEN: A warning asks to set the previous connection first and the change is cancelled.
        """
        window = parameter_editor_window
        model, components = _install_connection_model(window, SERIAL3_ROWS, fc_parameters=SERIAL_FC, connection=None)
        ask = _answers(window)

        with patch.object(model, "update_vehicle_components") as update:
            _propose_connection(window, {"GNSS": {"Type": "SERIAL4"}})

        update.assert_not_called()
        ask.assert_not_called()
        cast("MagicMock", window.ui.show_warning).assert_called_once_with(
            "Connection change unavailable",
            "The previous connection is not configured. Set it before changing the connection.",
        )
        assert components == {"GNSS": {}}
        cast("MagicMock", window.root.after_idle).assert_called_once()

    def test_unknown_previous_connection_is_accepted_when_nothing_would_be_renamed(
        self, parameter_editor_window: ParameterEditorWindow
    ) -> None:
        """GIVEN no saved rows follow the connection, WHEN a first connection is selected, THEN it is applied silently."""
        window = parameter_editor_window
        model, components = _install_connection_model(window, {"BATT_MONITOR": 4.0}, fc_parameters={}, connection=None)
        ask = _answers(window)

        _propose_connection(window, {"GNSS": {"Type": "SERIAL4"}})

        ask.assert_not_called()
        cast("MagicMock", window.ui.show_warning).assert_not_called()
        assert components == {"GNSS": {"Type": "SERIAL4"}}
        assert set(model.current_step_parameters) == {"BATT_MONITOR"}

    def test_steps_without_a_connection_rule_apply_component_changes_without_dialogs(
        self, parameter_editor_window: ParameterEditorWindow
    ) -> None:
        """GIVEN a step without rename_connection, WHEN a component changes, THEN no dialog is shown."""
        window = parameter_editor_window
        model, components = _install_connection_model(window, SERIAL3_ROWS, fc_parameters=SERIAL_FC, step={})
        ask = _answers(window)

        _propose_connection(window, {"GNSS": {"Type": "SERIAL4"}})

        ask.assert_not_called()
        cast("MagicMock", window.ui.show_warning).assert_not_called()
        assert components == {"GNSS": {"Type": "SERIAL4"}}
        assert set(model.current_step_parameters) == set(SERIAL3_ROWS)

    @pytest.mark.parametrize("already_saved", [False, True], ids=["unsaved-additions", "saved-settings"])
    def test_rename_onto_an_existing_parameter_is_blocked_and_lists_the_pairs(
        self, parameter_editor_window: ParameterEditorWindow, already_saved: bool
    ) -> None:
        """
        Block a rename whose target already exists.

        GIVEN: SERIAL3 rows and independent baud and protocol rows already present for SERIAL4
        WHEN: The user selects SERIAL4
        THEN: The warning lists both conflicting settings on separate lines, and the change is cancelled.
        """
        window = parameter_editor_window
        destination_rows = {"SERIAL4_BAUD": 57.0, "SERIAL4_PROTOCOL": -1.0}
        saved_rows = {**SERIAL3_ROWS, **destination_rows} if already_saved else SERIAL3_ROWS
        model, components = _install_connection_model(window, saved_rows, fc_parameters=SERIAL_FC)
        if not already_saved:
            for name in destination_rows:
                model.add_parameter_to_current_file(name)
        ask = _answers(window)

        with patch.object(model, "update_vehicle_components") as update:
            _propose_connection(window, {"GNSS": {"Type": "SERIAL4"}})

        update.assert_not_called()
        ask.assert_not_called()
        title, message = cast("MagicMock", window.ui.show_warning).call_args.args
        assert title == "Connection parameter conflict"
        assert message.startswith("Destination parameters already exist. Resolve them before changing the connection:")
        assert message.splitlines()[-2:] == ["SERIAL3_BAUD → SERIAL4_BAUD", "SERIAL3_PROTOCOL → SERIAL4_PROTOCOL"]
        assert components == {"GNSS": {"Type": "SERIAL3"}}
        cast("MagicMock", window.root.after_idle).assert_called_once()

    def test_changes_that_keep_the_connection_are_not_checked_for_conflicts(
        self, parameter_editor_window: ParameterEditorWindow
    ) -> None:
        """GIVEN an occupied SERIAL4 row, WHEN another component field changes, THEN no conflict or rename dialog appears."""
        window = parameter_editor_window
        model, components = _install_connection_model(window, SERIAL3_ROWS, fc_parameters=SERIAL_FC)
        model.add_parameter_to_current_file("SERIAL4_BAUD")
        ask = _answers(window)

        _propose_connection(window, {"GNSS": {"Type": "SERIAL3", "Brand": "u-blox"}})

        ask.assert_not_called()
        cast("MagicMock", window.ui.show_warning).assert_not_called()
        assert components == {"GNSS": {"Type": "SERIAL3", "Brand": "u-blox"}}

    @pytest.mark.parametrize(
        ("doc_dict", "fc_parameters"),
        [
            ({"SERIAL3_PROTOCOL": {"ReadOnly": True}}, SERIAL_FC),
            ({}, {"SERIAL3_BAUD": 57.0, "SERIAL4_BAUD": 57.0, "SERIAL4_PROTOCOL": -1.0}),
        ],
        ids=["read_only", "unknown_to_firmware"],
    )
    def test_serial_port_that_cannot_be_disabled_is_reported_and_left_unchanged(
        self, parameter_editor_window: ParameterEditorWindow, doc_dict: dict, fc_parameters: dict[str, float]
    ) -> None:
        """
        Warn instead of offering to disable a port that cannot be disabled.

        GIVEN: A SERIAL3_PROTOCOL row that is read-only or unknown to the connected firmware
        WHEN: The user accepts the rename to SERIAL4
        THEN: Only the rename is asked, a warning says the port is unchanged, and no SERIAL3_PROTOCOL row is staged.
        """
        window = parameter_editor_window
        model, _ = _install_connection_model(window, SERIAL3_ROWS, fc_parameters=fc_parameters, doc_dict=doc_dict)
        ask = _answers(window, [True])

        _propose_connection(window, {"GNSS": {"Type": "SERIAL4"}})

        assert ask.call_count == 1
        cast("MagicMock", window.ui.show_warning).assert_called_once_with(
            "Serial port unchanged",
            "Cannot disable SERIAL3_PROTOCOL: it is unavailable, read-only, or not verified.",
        )
        assert "SERIAL3_PROTOCOL" not in model.current_step_parameters
        assert model.current_step_parameters["SERIAL4_PROTOCOL"].get_new_value() == 5.0

    def test_changing_away_from_a_non_serial_connection_does_not_offer_to_disable_a_port(
        self, parameter_editor_window: ParameterEditorWindow
    ) -> None:
        """GIVEN CAN1 rows, WHEN the connection becomes CAN2, THEN only the rename is asked."""
        window = parameter_editor_window
        model, _ = _install_connection_model(
            window, {"CAN_P1_DRIVER": 1.0}, fc_parameters={"CAN_P1_DRIVER": 1.0, "CAN_P2_DRIVER": 0.0}, connection="CAN1"
        )
        ask = _answers(window, [True])

        _propose_connection(window, {"GNSS": {"Type": "CAN2"}})

        assert [call.args[0] for call in ask.call_args_list] == ["Change connection?"]
        cast("MagicMock", window.ui.show_warning).assert_not_called()
        assert set(model.current_step_parameters) == {"CAN_P2_DRIVER"}

    def test_old_serial_port_without_a_protocol_row_is_not_offered_for_disabling(
        self, parameter_editor_window: ParameterEditorWindow
    ) -> None:
        """GIVEN no SERIAL3_PROTOCOL row, WHEN SERIAL4 is selected, THEN only the rename is asked."""
        window = parameter_editor_window
        model, _ = _install_connection_model(window, {"SERIAL3_BAUD": 57.0}, fc_parameters=SERIAL_FC)
        ask = _answers(window, [True])

        _propose_connection(window, {"GNSS": {"Type": "SERIAL4"}})

        assert ask.call_count == 1
        cast("MagicMock", window.ui.show_warning).assert_not_called()
        assert set(model.current_step_parameters) == {"SERIAL4_BAUD"}

    def test_disabling_the_old_serial_port_ignores_the_documented_range_of_the_protocol(
        self, parameter_editor_window: ParameterEditorWindow
    ) -> None:
        """GIVEN docs that give SERIAL3_PROTOCOL a minimum of 0, WHEN the user disables it, THEN -1 is still staged."""
        window = parameter_editor_window
        model, _ = _install_connection_model(
            window, SERIAL3_ROWS, fc_parameters=SERIAL_FC, doc_dict={"SERIAL3_PROTOCOL": {"min": 0, "max": 50}}
        )
        _answers(window, [True, True])

        _propose_connection(window, {"GNSS": {"Type": "SERIAL4"}})

        cast("MagicMock", window.ui.show_warning).assert_not_called()
        assert model.current_step_parameters["SERIAL3_PROTOCOL"].get_new_value() == -1.0

    def test_rejected_value_for_the_old_serial_row_is_reported(self, parameter_editor_window: ParameterEditorWindow) -> None:
        """GIVEN the old row rejects its new value, WHEN the user disables it, THEN a warning is shown."""
        window = parameter_editor_window
        model, _ = _install_connection_model(window, SERIAL3_ROWS, fc_parameters=SERIAL_FC)
        _answers(window, [True, True])
        rejected = ParameterValueUpdateResult(ParameterValueUpdateStatus.ERROR, title="Invalid value", message="bad")

        with patch.object(model, "update_parameter_value", return_value=rejected):
            _propose_connection(window, {"GNSS": {"Type": "SERIAL4"}})

        cast("MagicMock", window.ui.show_warning).assert_called_once_with(
            "Serial port unchanged", "Could not change SERIAL3_PROTOCOL."
        )


class TestPluginLayoutLifecycle:
    """Exercise plugin layout decisions and cleanup flows."""

    @pytest.mark.parametrize("dialog", ["step_info", "copy_fc_values", "upload_confirmation"])
    @pytest.mark.parametrize("fail", [False, True])
    def test_step_dialog_component_sync_defers_plugin_until_workflow_finishes(
        self,
        parameter_editor_window: ParameterEditorWindow,
        parameter_editor: MagicMock,
        dialog: str,
        fail: bool,
    ) -> None:
        """
        Inline editor callbacks cannot restore a plugin during step dialogs or upload.

        GIVEN: A new step has a different plugin and an outgoing component editor still exists.
        WHEN: A workflow dialog syncs that editor before the configured upload starts.
        THEN: Component changes are synced but the plugin loads only after completion or failure.
        """
        editor = parameter_editor_window
        # This test covers dialogs in the synchronous workflow used by older firmware.
        parameter_editor.supports_fc_parameter_presence_check = False
        editor.current_plugin = {"name": "old_plugin", "placement": "left"}
        editor.current_plugin_view = MagicMock()
        new_plugin = {"name": "new_plugin", "placement": "left"}
        parameter_editor.get_plugin.return_value = new_plugin
        parameter_editor.get_instructions_popup.return_value = None
        parameter_editor._handle_file_jump_workflow.return_value = "01_initial.param"
        parameter_editor._repopulate_configuration_step_parameters.return_value = ([], [("Step", "Information")])
        parameter_editor.handle_param_file_change_workflow.side_effect = partial(
            ParameterEditor.handle_param_file_change_workflow, parameter_editor
        )
        parameter_editor.complete_param_file_change.side_effect = partial(
            ParameterEditor.complete_param_file_change, parameter_editor
        )
        components = {"Battery": {"Specifications": {"Volt per cell max": 4.2}}}
        editor.inline_component_editor = MagicMock()
        editor.inline_component_editor.get_component_data.return_value = {"Components": components}

        with (
            patch.object(editor, "_update_plugin_layout") as load_plugin,
            patch.object(editor, "_do_tempcal_imu"),
            patch.object(editor, "_should_copy_fc_values_to_file", return_value=False) as copy_values,
            patch.object(editor, "_should_upload_file_to_fc", return_value=True) as upload,
        ):

            def sync_during_dialog(*_args: object) -> bool:
                assert parameter_editor.current_file == "01_initial.param"
                assert not editor._configured_upload_active
                editor._on_component_data_changed()
                parameter_editor.update_vehicle_components.assert_called_once_with(components)
                parameter_editor.rebuild_current_step_parameters.assert_called_once_with(())
                load_plugin.assert_not_called()
                assert editor.current_plugin_view is None
                if fail:
                    message = "dialog failed"
                    raise RuntimeError(message)
                return False

            callbacks = {"step_info": editor.ui.show_info, "copy_fc_values": copy_values, "upload_confirmation": upload}
            cast("MagicMock", callbacks[dialog]).side_effect = sync_during_dialog
            if fail:
                with pytest.raises(RuntimeError, match="dialog failed"):
                    editor.on_param_file_combobox_change(None)
            else:
                editor.on_param_file_combobox_change(None)
                upload.assert_called_once_with("01_initial.param")

        load_plugin.assert_called_once_with(new_plugin, force_reload=True)
        assert not editor._param_file_change_active
        assert not editor._configured_upload_active

    def test_user_refreshes_same_plugin_without_layout_changes(self, parameter_editor_window: ParameterEditorWindow) -> None:
        parameter_editor_window.current_plugin = {"name": "alpha", "placement": "left"}
        parameter_editor_window.current_plugin_view = MagicMock()

        with (
            patch.object(parameter_editor_window, "_swap_plugin_in_place") as mock_swap,
            patch.object(parameter_editor_window, "_rebuild_plugin_layout") as mock_rebuild,
        ):
            parameter_editor_window._update_plugin_layout(parameter_editor_window.current_plugin)

        mock_swap.assert_not_called()
        mock_rebuild.assert_not_called()

    @pytest.mark.parametrize("forced", [False, True])
    @pytest.mark.parametrize("final_file", ["00_previous.param", "01_initial.param"])
    def test_step_workflow_removes_outgoing_plugin_before_any_dialog(
        self,
        parameter_editor_window: ParameterEditorWindow,
        parameter_editor: MagicMock,
        forced: bool,
        final_file: str,
    ) -> None:
        """
        Step changes and forced refreshes release all outgoing plugin functionality.

        GIVEN: A plugin with controls and polling is active in the current step.
        WHEN: A transition runs, possibly returning to the original step.
        THEN: Its safety cleanup finishes before workflow dialogs and the final plugin is loaded.
        """
        editor = parameter_editor_window
        plugin = MagicMock()
        editor.current_plugin_view = plugin
        parameter_editor.current_file = "01_initial.param" if forced else "00_previous.param"

        def destroy() -> None:
            plugin.on_deactivate.assert_called_once_with()

        plugin.destroy.side_effect = destroy

        def workflow(*_args, **_kwargs) -> tuple[str, bool]:
            plugin.destroy.assert_called_once_with()
            assert editor.current_plugin_view is None
            parameter_editor.current_file = final_file
            return final_file, True

        parameter_editor.handle_param_file_change_workflow.side_effect = workflow
        with patch.object(editor, "_update_plugin_layout") as refresh:
            editor.on_param_file_combobox_change(None, forced=forced)

        parameter_editor.get_plugin.assert_called_once_with(final_file)
        refresh.assert_called_once_with(parameter_editor.get_plugin.return_value, force_reload=True)
        plugin.on_activate.assert_not_called()
        plugin.on_suspend.assert_not_called()

    def test_failed_plugin_safety_cleanup_prevents_step_workflow(
        self, parameter_editor_window: ParameterEditorWindow, parameter_editor: MagicMock
    ) -> None:
        """
        A failed safety stop prevents a configuration step transition.

        GIVEN: An outgoing plugin cannot complete its safety stop.
        WHEN: The user attempts to leave the step.
        THEN: No transfer or other step workflow starts and the error propagates.
        """
        editor = parameter_editor_window
        plugin = MagicMock()
        editor.current_plugin_view = plugin
        plugin.on_deactivate.side_effect = RuntimeError("motor stop failed")
        parameter_editor.current_file = "00_previous.param"

        with pytest.raises(RuntimeError, match="motor stop failed"):
            editor.on_param_file_combobox_change(None)

        parameter_editor.handle_param_file_change_workflow.assert_not_called()
        plugin.destroy.assert_not_called()
        assert editor.current_plugin_view is plugin

    def test_user_swaps_plugin_with_matching_placement(self, parameter_editor_window: ParameterEditorWindow) -> None:
        parameter_editor_window.current_plugin = {"name": "alpha", "placement": "left"}
        new_plugin = {"name": "beta", "placement": "left"}

        with (
            patch.object(parameter_editor_window, "_swap_plugin_in_place") as mock_swap,
            patch.object(parameter_editor_window, "_rebuild_plugin_layout") as mock_rebuild,
        ):
            parameter_editor_window._update_plugin_layout(new_plugin)

        mock_swap.assert_called_once_with(new_plugin)
        mock_rebuild.assert_not_called()

    def test_user_rebuilds_layout_when_plugin_placement_changes(self, parameter_editor_window: ParameterEditorWindow) -> None:
        parameter_editor_window.current_plugin = None
        plugin = {"name": "gamma", "placement": "top"}

        with (
            patch.object(parameter_editor_window, "_swap_plugin_in_place") as mock_swap,
            patch.object(parameter_editor_window, "_rebuild_plugin_layout") as mock_rebuild,
        ):
            parameter_editor_window._update_plugin_layout(plugin)

        mock_swap.assert_not_called()
        mock_rebuild.assert_called_once_with(plugin)

    def test_user_cleans_up_plugin_views_before_loading_new_layout(
        self, parameter_editor_window: ParameterEditorWindow
    ) -> None:
        plugin_view = MagicMock()
        plugin_view.on_deactivate = MagicMock()
        plugin_view.destroy = MagicMock()
        parameter_editor_window.current_plugin_view = plugin_view
        paned = MagicMock()
        parameter_editor_window.parameter_area_paned = paned

        parameter_editor_window._cleanup_plugin_views()

        plugin_view.on_deactivate.assert_called_once()
        plugin_view.destroy.assert_called_once()
        paned.destroy.assert_called_once()
        assert parameter_editor_window.current_plugin_view is None
        assert parameter_editor_window.parameter_area_paned is None

    def test_user_gets_warning_when_plugin_cleanup_hooks_fail(self, parameter_editor_window: ParameterEditorWindow) -> None:
        plugin_view = MagicMock()
        plugin_view.on_deactivate.side_effect = AttributeError("missing")
        plugin_view.destroy.side_effect = tk.TclError("boom")
        parameter_editor_window.current_plugin_view = plugin_view
        paned = MagicMock()
        paned.destroy.side_effect = AttributeError("gone")
        parameter_editor_window.parameter_area_paned = paned

        with patch("ardupilot_methodic_configurator.frontend_tkinter_parameter_editor.logging_warning") as mock_warn:
            parameter_editor_window._cleanup_plugin_views()

        assert mock_warn.call_count == 3
        assert parameter_editor_window.current_plugin_view is None
        assert parameter_editor_window.parameter_area_paned is None

    def test_user_swaps_left_plugin_updates_existing_container(self, parameter_editor_window: ParameterEditorWindow) -> None:
        plugin_view = MagicMock()
        parameter_editor_window.current_plugin_view = plugin_view
        parameter_editor_window.parameter_area_paned = MagicMock()
        parameter_editor_window.parameter_area_paned.panes.return_value = ("pane",)
        plugin_parent = MagicMock()
        existing_child = MagicMock()
        plugin_parent.winfo_children.return_value = [existing_child]
        parameter_editor_window.parameter_area_paned.nametowidget.return_value = plugin_parent
        plugin = {"name": "beta", "placement": "left"}

        with patch.object(parameter_editor_window, "_load_plugin") as mock_load:
            parameter_editor_window._swap_plugin_in_place(plugin)

        plugin_view.destroy.assert_called_once()
        existing_child.destroy.assert_called_once()
        mock_load.assert_called_once_with(plugin_parent, plugin)
        assert parameter_editor_window.current_plugin == plugin

    def test_user_swaps_top_plugin_updates_existing_container(self, parameter_editor_window: ParameterEditorWindow) -> None:
        class DummyFrame:  # pylint: disable=too-few-public-methods
            """Minimal container that mimics ttk.Frame for plugin layout tests."""

            def __init__(self, master: DummyFrame | None = None) -> None:
                self._children: list[object] = []
                self.master = master
                self.rowconfigure = MagicMock()

            def winfo_children(self) -> list[object]:
                return self._children

        top_container = DummyFrame()
        plugin_holder = DummyFrame(top_container)
        child = MagicMock()
        plugin_holder._children = [child]
        top_container._children = [plugin_holder]
        parameter_editor_window.parameter_area_container.winfo_children = MagicMock(return_value=[top_container])
        plugin = {"name": "gamma", "placement": "top"}

        with (
            patch("ardupilot_methodic_configurator.frontend_tkinter_parameter_editor.ttk.Frame", DummyFrame),
            patch.object(parameter_editor_window, "_load_plugin") as mock_load,
        ):
            parameter_editor_window._swap_plugin_in_place(plugin)

        child.destroy.assert_called_once()
        mock_load.assert_called_once_with(plugin_holder, plugin)
        assert parameter_editor_window.current_plugin == plugin


class TestPluginLayoutRebuild:
    """Cover the layout rebuild logic for each placement."""

    @pytest.mark.parametrize(
        "result_step",
        [("27_autotune_pitch_RatePD_results.param", "PIT"), ("36_autotune_roll_results.param", "RLL")],
        ids=["heli", "copter"],
    )
    @pytest.mark.parametrize(
        "window_size", [(990, 688), (990, 520), (1100, 500)], ids=["768-screen", "600-screen", "short-window"]
    )
    def test_user_can_apply_gain_backoff_and_read_feedback_on_short_screens(  # noqa: PLR0915 # pylint: disable=too-many-statements,too-many-locals
        self,
        parameter_editor_window: ParameterEditorWindow,
        layout_root: tk.Tk,
        window_size: tuple[int, int],
        result_step: tuple[str, str],
    ) -> None:
        """
        Non-scrollable top controls stay usable without sacrificing scrollable assistants.

        GIVEN: AutoTune results below a fixed header on a short screen
        WHEN: The user resizes, applies back-off and switches between top plugins in place
        THEN: All back-off controls and feedback remain visible, and orientation still scrolls
        """
        root = layout_root
        editor = parameter_editor_window
        parameter_editor = cast("MagicMock", editor.parameter_editor)
        width, height = window_size
        filename, axis = result_step
        window = tk.Toplevel(root)
        window.geometry(f"{width}x{height}+0+0")
        editor.root = window
        editor.main_frame = ttk.Frame(window)
        editor.main_frame.place(width=width, height=height)
        header = ttk.Frame(editor.main_frame, height=300)
        header.pack(side="top", fill="x")
        header.pack_propagate(flag=False)
        editor.parameter_area_container = ttk.Frame(editor.main_frame)
        editor.parameter_area_container.pack(side="top", fill="both", expand=True)
        buttons = ttk.Frame(editor.main_frame)
        buttons.pack(side="bottom", fill="x")
        ttk.Button(buttons, text="Upload parameters\nand advance").pack()
        parameter_editor.current_file = filename
        parameter_editor.current_step_parameters = {
            f"ATC_RAT_{axis}_{term}": ArduPilotParameter(f"ATC_RAT_{axis}_{term}", Par(0.2, "AutoTune result"))
            for term in ("P", "I", "D")
        }
        parameter_editor.should_display_bitmask_parameter_editor_usage.return_value = False
        backoff_model = AutotuneGainBackoffDataModel(parameter_editor)
        orientation_model = MagicMock(spec=AhrsOrientationDataModel)
        orientation_model.get_required_steps.return_value = ("LEVEL", "NOSE DOWN", "RIGHT")
        orientation_model.validate_detection_prerequisites.return_value = (True, "")
        parameter_editor.create_plugin_data_model.side_effect = lambda name: (
            orientation_model if name == PLUGIN_AHRS_ORIENTATION else backoff_model
        )
        registry = PluginFactory()
        registry.register(
            PLUGIN_AUTOTUNE_GAIN_BACKOFF,
            lambda parent, model, window: AutotuneGainBackoffView(
                parent, cast("AutotuneGainBackoffDataModel", model), cast("BaseWindow", window)
            ),
        )
        registry.register(
            PLUGIN_AHRS_ORIENTATION,
            lambda parent, model, window: AhrsOrientationView(
                parent, cast("AhrsOrientationDataModel", model), cast("BaseWindow", window)
            ),
        )

        try:
            root.update_idletasks()
            editor._bind_parameter_layout_events()
            with (
                patch.object(parameter_editor_module, "plugin_factory", registry),
                patch.object(AhrsOrientationView, "_start_imu_polling"),
            ):
                for name in (
                    PLUGIN_AUTOTUNE_GAIN_BACKOFF,
                    PLUGIN_AHRS_ORIENTATION,
                    PLUGIN_AUTOTUNE_GAIN_BACKOFF,
                    PLUGIN_AHRS_ORIENTATION,
                ):
                    previous_container = editor.parameter_area_container
                    previous_table = editor.parameter_editor_table
                    previous_plugin = editor.current_plugin
                    editor._update_plugin_layout({"name": name, "placement": "top"})
                    if previous_plugin is not None:
                        assert editor.parameter_area_container is previous_container
                        assert editor.parameter_editor_table is previous_table
                    editor.parameter_editor_table.repopulate_table(show_only_differences=False, gui_complexity="normal")
                    for client_height in (height, height - 40, height):
                        editor.main_frame.place_configure(height=client_height)
                        root.update_idletasks()
                        editor._resize_parameter_area_to_fit()
                        root.update_idletasks()

                        if name == PLUGIN_AUTOTUNE_GAIN_BACKOFF:
                            view = cast("AutotuneGainBackoffView", editor.current_plugin_view)
                            assert view.winfo_height() >= view.winfo_reqheight()
                            gain = parameter_editor.current_step_parameters[f"ATC_RAT_{axis}_P"]
                            previous_gain = gain.get_new_value()
                            view.apply_button.invoke()
                            root.update_idletasks()
                            assert gain.get_new_value() == pytest.approx(previous_gain * 0.75)
                            assert "Updated gains:" in view.status.get()
                            assert view.winfo_height() >= view.winfo_reqheight()
                            for widget in (*view.winfo_children(), view.entry, view.apply_button):
                                assert widget.winfo_ismapped()
                                assert view.winfo_rooty() <= widget.winfo_rooty()
                                assert widget.winfo_rooty() + widget.winfo_height() <= (
                                    view.winfo_rooty() + view.winfo_height()
                                )
                            assert editor.parameter_container.winfo_height() > 1
                        else:
                            assert editor.parameter_container.winfo_height() >= 120
                            orientation_view = cast("AhrsOrientationView", editor.current_plugin_view)
                            canvas = orientation_view._scroll_frame.canvas
                            canvas.yview_moveto(1)
                            root.update_idletasks()
                            assert canvas.yview()[0] > 0
                            assert canvas.yview()[1] == pytest.approx(1)
                        assert buttons.winfo_height() == buttons.winfo_reqheight()
                        assert buttons.winfo_y() + buttons.winfo_height() <= client_height
        finally:
            window.destroy()

    @pytest.mark.parametrize("queued_refit", [False, True], ids=["no-refit", "queued-refit"])
    def test_user_can_read_parameters_after_a_plugin_activation_dialog(  # noqa: PLR0915
        self, parameter_editor_window: ParameterEditorWindow, layout_root: tk.Tk, queued_refit: bool
    ) -> None:
        """
        A modal prerequisite warning must not collapse the adjacent parameter pane.

        GIVEN: A left AHRS assistant whose prerequisites fail during activation
        WHEN: Its real modal Tk warning runs a nested event loop while layout is rebuilt
        THEN: Both panes and the navigation remain usable, including on a revisit
        """
        root = layout_root
        editor = parameter_editor_window
        window = tk.Toplevel(root)
        window.geometry("990x600+0+0")
        editor.root = window
        editor.main_frame = ttk.Frame(window)
        editor.main_frame.place(width=990, height=600)
        editor.parameter_area_container = ttk.Frame(editor.main_frame)
        editor.parameter_area_container.pack(fill="both", expand=True)
        buttons = ttk.Frame(editor.main_frame)
        buttons.pack(side="bottom", fill="x")
        ttk.Button(buttons, text="Skip").pack()
        cast("MagicMock", editor.parameter_editor).current_step_parameters = {}
        model = MagicMock(spec=AhrsOrientationDataModel)
        model.get_required_steps.return_value = ("LEVEL", "NOSE DOWN", "RIGHT")
        model.is_connected.return_value = True
        model.validate_detection_prerequisites.return_value = (False, "IMU data unavailable")
        cast("MagicMock", editor.parameter_editor).create_plugin_data_model.return_value = model
        registry = PluginFactory()
        registry.register(
            PLUGIN_AHRS_ORIENTATION,
            lambda parent, model, window: AhrsOrientationView(
                parent, cast("AhrsOrientationDataModel", model), cast("BaseWindow", window)
            ),
        )

        def show_modal_warning(title: str, message: str) -> None:
            # A Tk modal dialog is portable; Windows' native messagebox cannot
            # be dismissed through Tk. This still runs a real nested wait loop.
            dialog = tk.Toplevel(window)
            dialog.title(title)
            dialog.transient(window)
            ttk.Label(dialog, text=message).pack()
            ttk.Button(dialog, text="OK", command=dialog.destroy).pack()
            dialog.grab_set()
            dialog.after(20, dialog.destroy)
            dialog.wait_window()

        try:
            root.update_idletasks()
            editor._bind_parameter_layout_events()
            with (
                patch.object(parameter_editor_module, "plugin_factory", registry),
                patch.object(AhrsOrientationView, "_start_imu_polling"),
                patch(
                    "ardupilot_methodic_configurator.plugins.frontend_tkinter_ahrs_orientation.showerror",
                    side_effect=show_modal_warning,
                ) as warning,
            ):
                for _ in range(2):
                    if queued_refit:
                        editor._on_main_frame_resize(tk.Event())
                    editor._rebuild_plugin_layout({"name": PLUGIN_AHRS_ORIENTATION, "placement": "left"})
                    editor.parameter_editor_table.repopulate_table(show_only_differences=False, gui_complexity="normal")
                    editor._resize_parameter_area_to_fit()
                    root.update_idletasks()

                    assert editor.parameter_container.winfo_width() > 100
                    assert editor.parameter_editor_table.winfo_width() > 100
                    assert editor.current_plugin_view is not None
                    assert cast("tk.Widget", editor.current_plugin_view).winfo_width() >= 500
                    assert buttons.winfo_height() == buttons.winfo_reqheight()
                    assert buttons.winfo_y() + buttons.winfo_height() <= 600
                    editor._rebuild_plugin_layout(None)
                    root.update_idletasks()
                assert warning.call_count == 2
                assert "Not Ready" in warning.call_args.args[0]
        finally:
            window.destroy()

    @pytest.mark.parametrize("component_visible", [True, False], ids=["with-component", "without-component"])
    @pytest.mark.parametrize("height", [688, 820], ids=["768-screen", "1080-screen"])
    def test_user_can_edit_parameters_below_the_top_orientation_assistant(  # noqa: PLR0915 # pylint: disable=too-many-statements,too-many-locals
        self, parameter_editor_window: ParameterEditorWindow, layout_root: tk.Tk, height: int, component_visible: bool
    ) -> None:
        """
        Manual orientation remains usable alongside the scrollable assistant.

        GIVEN: A top orientation assistant and optionally a tall Frame component editor
        WHEN: The user opens, resizes and revisits the board-orientation step
        THEN: Parameter rows and navigation stay visible and the assistant can scroll
        """
        root = layout_root
        editor = parameter_editor_window
        window = tk.Toplevel(root)
        window.geometry(f"990x{height}+0+0")
        editor.root = window
        editor.main_frame = ttk.Frame(window)
        editor.main_frame.place(width=990, height=height)
        header = ttk.Frame(editor.main_frame, height=300)
        header.pack(side="top", fill="x")
        header.pack_propagate(flag=False)
        editor.inline_component_container = ttk.LabelFrame(editor.main_frame)
        editor.parameter_area_container = ttk.Frame(editor.main_frame)
        editor.parameter_area_container.pack(side="top", fill="both", expand=True)
        if component_visible:
            editor.inline_component_container.pack(side="top", before=editor.parameter_area_container, fill="x")
            scroll_frame = ScrollFrame(editor.inline_component_container)
            scroll_frame.pack(fill="both", expand=True)
            for _ in range(20):
                ttk.Entry(scroll_frame.view_port).pack(fill="x")
            editor.inline_component_scroll_frame = scroll_frame
        buttons = ttk.Frame(editor.main_frame)
        buttons.pack(side="bottom", fill="x")
        ttk.Button(buttons, text="Upload parameters\nand advance").pack()
        cast("MagicMock", editor.parameter_editor).current_step_parameters = {
            "AHRS_ORIENTATION": ArduPilotParameter("AHRS_ORIENTATION", Par(0, "Board orientation"))
        }
        cast("MagicMock", editor.parameter_editor).should_display_bitmask_parameter_editor_usage.return_value = False
        model = MagicMock(spec=AhrsOrientationDataModel)
        model.get_required_steps.return_value = ("LEVEL", "NOSE DOWN", "RIGHT")
        model.validate_detection_prerequisites.return_value = (True, "")
        cast("MagicMock", editor.parameter_editor).create_plugin_data_model.return_value = model
        registry = PluginFactory()
        registry.register(
            PLUGIN_AHRS_ORIENTATION,
            lambda parent, model, window: AhrsOrientationView(
                parent, cast("AhrsOrientationDataModel", model), cast("BaseWindow", window)
            ),
        )

        try:
            root.update_idletasks()
            if editor.inline_component_scroll_frame is not None:
                editor._inline_component_chrome_height = (
                    editor.inline_component_container.winfo_reqheight()
                    - editor.inline_component_scroll_frame.winfo_reqheight()
                )
            editor._bind_parameter_layout_events()
            with (
                patch.object(parameter_editor_module, "plugin_factory", registry),
                patch.object(AhrsOrientationView, "_start_imu_polling"),
            ):
                for _ in range(2):
                    editor._rebuild_plugin_layout({"name": PLUGIN_AHRS_ORIENTATION, "placement": "top"})
                    editor.parameter_editor_table.repopulate_table(show_only_differences=False, gui_complexity="normal")
                    for client_height in (height, height - 40, height):
                        editor.main_frame.place_configure(height=client_height)
                        root.update_idletasks()
                        editor._resize_parameter_area_to_fit()
                        root.update_idletasks()

                        assert editor.parameter_container.winfo_height() >= 120
                        table = editor.parameter_editor_table
                        value_widget = table._new_value_widgets["AHRS_ORIENTATION"]
                        assert not value_widget.instate(["disabled"])
                        assert table.canvas.winfo_rooty() <= value_widget.winfo_rooty()
                        assert value_widget.winfo_rooty() + value_widget.winfo_height() <= (
                            table.canvas.winfo_rooty() + table.canvas.winfo_height()
                        )
                        assert buttons.winfo_height() == buttons.winfo_reqheight()
                        assert buttons.winfo_y() + buttons.winfo_height() <= client_height
                        view = cast("AhrsOrientationView", editor.current_plugin_view)
                        canvas = view._scroll_frame.canvas
                        assert canvas.winfo_height() >= view._continue_btn.winfo_reqheight() + 8
                        canvas.yview_moveto(1)
                        root.update_idletasks()
                        # Screen coordinates can lag scrolling under a withdrawn Windows root.
                        # Translate the button position through its parents into canvas coordinates.
                        button_y = canvas.coords(view._scroll_frame.canvas_window)[1]
                        ancestor: tk.Misc = view._continue_btn
                        while ancestor is not view._scroll_frame.view_port:
                            button_y += ancestor.winfo_y()
                            parent = ancestor.master
                            assert parent is not None
                            ancestor = parent
                        scroll_top, scroll_bottom = map(float, canvas.cget("scrollregion").split()[1::2])
                        canvas.yview_moveto((button_y - scroll_top) / (scroll_bottom - scroll_top))
                        root.update_idletasks()
                        assert canvas.canvasy(0) <= button_y
                        assert button_y + view._continue_btn.winfo_height() <= canvas.canvasy(canvas.winfo_height())
                    editor._rebuild_plugin_layout(None)
                    root.update_idletasks()
        finally:
            window.destroy()

    def test_user_rebuilds_left_layout_with_split_view(self, parameter_editor_window: ParameterEditorWindow) -> None:
        parameter_editor_window.parameter_area_container = _build_parameter_area_container()
        parameter_editor_window.main_frame = MagicMock()
        created_frames: list[MagicMock] = []

        def frame_side_effect(*_args: object, **_kwargs: object) -> MagicMock:
            frame = MagicMock()
            frame.pack = MagicMock()
            frame.winfo_children = MagicMock(return_value=[])
            created_frames.append(frame)
            return frame

        paned = MagicMock()
        paned.add = MagicMock()
        paned.pack = MagicMock()
        paned.paneconfigure = MagicMock()
        table = MagicMock()
        table.pack = MagicMock()
        plugin = {"name": "alpha", "placement": "left"}

        with (
            patch(
                "ardupilot_methodic_configurator.frontend_tkinter_parameter_editor.ttk.Frame",
                side_effect=frame_side_effect,
            ),
            patch(
                "ardupilot_methodic_configurator.frontend_tkinter_parameter_editor.tk.PanedWindow",
                return_value=paned,
            ),
            patch(
                "ardupilot_methodic_configurator.frontend_tkinter_parameter_editor.ParameterEditorTable",
                return_value=table,
            ),
            patch.object(parameter_editor_window, "_load_plugin") as mock_load,
        ):
            parameter_editor_window._rebuild_plugin_layout(plugin)

        assert parameter_editor_window.parameter_container is created_frames[2]
        mock_load.assert_called_once_with(created_frames[1], plugin)
        table.pack.assert_called_once_with(side="top", fill="both", expand=True)

    @pytest.mark.parametrize("defer_geometry", [False, True], ids=["immediate", "sequoia"])
    @pytest.mark.parametrize(("width", "height"), [(990, 600), (1100, 500), (990, 440)])
    def test_user_can_read_parameters_after_revisiting_a_left_plugin_step(  # pylint: disable=too-many-arguments,too-many-positional-arguments
        self,
        parameter_editor_window: ParameterEditorWindow,
        parameter_editor: MagicMock,
        root: tk.Tk,
        width: int,
        height: int,
        defer_geometry: bool,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        """
        Left plugin steps preserve usable parameter table width and visible buttons.

        GIVEN: A registered plugin requires a flight controller that is disconnected
        WHEN: The user revisits its step with a refit queued before the layout rebuild
        THEN: The real parameter table remains readable and the Skip button stays visible
        """
        editor = parameter_editor_window
        monkeypatch.setattr(parameter_editor_module, "is_macos_sequoia_or_older", lambda: defer_geometry)
        window = tk.Toplevel(root)
        window.geometry(f"{width}x{height}+0+0")
        editor.root = window
        editor.main_frame = ttk.Frame(window)
        editor.main_frame.place(width=width, height=height)
        editor.parameter_area_container = ttk.Frame(editor.main_frame, height=300)
        editor.parameter_area_container.pack(side="top", fill="both", expand=True)
        buttons = ttk.Frame(editor.main_frame)
        buttons.pack(side="bottom", fill="x")
        ttk.Button(buttons, text="Skip").pack()
        parameter_editor.is_fc_connected = False
        parameter_editor.create_plugin_data_model.return_value = None
        parameter_editor.current_step_parameters = {}
        plugin_creator = MagicMock()
        registry = PluginFactory()
        registry.register(PLUGIN_RC_CALIBRATION, plugin_creator)

        try:
            if sys_platform == "win32":
                window.wait_visibility()
                _wait_for_layout(
                    window,
                    lambda: editor.main_frame.winfo_width() == width,
                )
            root.update_idletasks()
            editor._bind_parameter_layout_events()
            with patch.object(parameter_editor_module, "plugin_factory", registry):
                for _ in range(2):
                    editor._on_main_frame_resize(tk.Event())
                    editor._rebuild_plugin_layout({"name": PLUGIN_RC_CALIBRATION, "placement": "left"})
                    editor.parameter_editor_table.repopulate_table(show_only_differences=False, gui_complexity="normal")
                    root.update_idletasks()

                    if sys_platform == "win32":
                        _wait_for_layout(
                            window,
                            lambda: (
                                editor.parameter_container.winfo_width() > 1
                                and editor.parameter_editor_table.winfo_width() > 1
                            ),
                        )
                    assert editor.parameter_container.winfo_width() > 100
                    assert editor.parameter_editor_table.winfo_width() > 100
                    assert buttons.winfo_height() == buttons.winfo_reqheight()
                    assert buttons.winfo_y() + buttons.winfo_height() <= height

                    editor._rebuild_plugin_layout(None)
                    root.update_idletasks()
            plugin_creator.assert_not_called()
        finally:
            window.destroy()

    def test_user_rebuilds_top_layout_with_separator(self, parameter_editor_window: ParameterEditorWindow) -> None:
        parameter_editor_window.parameter_area_container = _build_parameter_area_container()
        parameter_editor_window.main_frame = MagicMock()
        created_frames: list[MagicMock] = []

        def frame_side_effect(*_args: object, **_kwargs: object) -> MagicMock:
            frame = MagicMock()
            frame.pack = MagicMock()
            frame.winfo_children = MagicMock(return_value=[])
            created_frames.append(frame)
            return frame

        table = MagicMock()
        table.pack = MagicMock()
        plugin = {"name": "beta", "placement": "top"}
        separator = MagicMock()

        with (
            patch(
                "ardupilot_methodic_configurator.frontend_tkinter_parameter_editor.ttk.Frame",
                side_effect=frame_side_effect,
            ),
            patch(
                "ardupilot_methodic_configurator.frontend_tkinter_parameter_editor.ttk.Separator",
                return_value=separator,
            ),
            patch(
                "ardupilot_methodic_configurator.frontend_tkinter_parameter_editor.ParameterEditorTable",
                return_value=table,
            ),
            patch.object(parameter_editor_window, "_load_plugin") as mock_load,
        ):
            parameter_editor_window._rebuild_plugin_layout(plugin)

        assert parameter_editor_window.parameter_container is created_frames[3]
        mock_load.assert_called_once_with(created_frames[2], plugin)
        separator.grid.assert_called_once_with(row=1, column=0, sticky="ew", pady=2)

    def test_user_rebuilds_simple_layout_when_no_plugin(self, parameter_editor_window: ParameterEditorWindow) -> None:
        parameter_editor_window.parameter_area_container = _build_parameter_area_container()
        parameter_editor_window.main_frame = MagicMock()
        table = MagicMock()
        table.pack = MagicMock()

        with (
            patch(
                "ardupilot_methodic_configurator.frontend_tkinter_parameter_editor.ttk.Frame",
                return_value=_build_parameter_area_container(),
            ),
            patch(
                "ardupilot_methodic_configurator.frontend_tkinter_parameter_editor.ParameterEditorTable",
                return_value=table,
            ),
        ):
            parameter_editor_window._rebuild_plugin_layout(None)

        assert parameter_editor_window.parameter_container is parameter_editor_window.parameter_area_container
        table.pack.assert_called_once_with(side="top", fill="both", expand=True)


class TestPluginLoading:
    """Validate plugin factory edge cases."""

    def test_user_sees_message_when_plugin_name_missing(self, parameter_editor_window: ParameterEditorWindow) -> None:
        parent_frame = MagicMock()

        with patch(
            "ardupilot_methodic_configurator.frontend_tkinter_parameter_editor.ttk.Label",
            return_value=MagicMock(pack=MagicMock()),
        ) as mock_label:
            parameter_editor_window._load_plugin(parent_frame, {})

        assert "Plugin configuration missing name" in mock_label.call_args.kwargs.get("text", "")

    def test_user_is_warned_when_plugin_is_unknown(self, parameter_editor_window: ParameterEditorWindow) -> None:
        parent_frame = MagicMock()
        plugin = {"name": "mystery"}

        with (
            patch("ardupilot_methodic_configurator.frontend_tkinter_parameter_editor.plugin_factory") as mock_factory,
            patch(
                "ardupilot_methodic_configurator.frontend_tkinter_parameter_editor.ttk.Label",
                return_value=MagicMock(pack=MagicMock()),
            ) as mock_label,
        ):
            mock_factory.is_registered.return_value = False
            parameter_editor_window._load_plugin(parent_frame, plugin)

        mock_factory.is_registered.assert_called_once_with("mystery")
        assert "Unknown plugin" in mock_label.call_args.kwargs.get("text", "")

    def test_user_is_informed_when_plugin_needs_fc_connection(self, parameter_editor_window: ParameterEditorWindow) -> None:
        parent_frame = MagicMock()
        plugin = {"name": "needs-fc"}
        param_editor_mock = cast("MagicMock", parameter_editor_window.parameter_editor)
        param_editor_mock.create_plugin_data_model = MagicMock(return_value=None)

        with (
            patch("ardupilot_methodic_configurator.frontend_tkinter_parameter_editor.plugin_factory") as mock_factory,
            patch(
                "ardupilot_methodic_configurator.frontend_tkinter_parameter_editor.ttk.Label",
                return_value=MagicMock(pack=MagicMock()),
            ) as mock_label,
        ):
            mock_factory.is_registered.return_value = True
            parameter_editor_window._load_plugin(parent_frame, plugin)

        assert "requires flight controller" in mock_label.call_args.kwargs.get("text", "")

    def test_user_gets_error_label_when_plugin_data_model_raises(self, parameter_editor_window: ParameterEditorWindow) -> None:
        parent_frame = MagicMock()
        plugin = {"name": "explosive"}
        param_editor_mock = cast("MagicMock", parameter_editor_window.parameter_editor)
        param_editor_mock.create_plugin_data_model = MagicMock(side_effect=ValueError("boom"))

        with (
            patch("ardupilot_methodic_configurator.frontend_tkinter_parameter_editor.plugin_factory") as mock_factory,
            patch(
                "ardupilot_methodic_configurator.frontend_tkinter_parameter_editor.ttk.Label",
                return_value=MagicMock(pack=MagicMock()),
            ) as mock_label,
        ):
            mock_factory.is_registered.return_value = True
            parameter_editor_window._load_plugin(parent_frame, plugin)

        assert "boom" in mock_label.call_args.kwargs.get("text", "")

    def test_user_sees_message_when_plugin_creation_returns_none(self, parameter_editor_window: ParameterEditorWindow) -> None:
        _ = self
        parent_frame = MagicMock()
        plugin = {"name": "ghost"}
        param_editor_mock = cast("MagicMock", parameter_editor_window.parameter_editor)
        param_editor_mock.create_plugin_data_model = MagicMock(return_value=MagicMock())

        with (
            patch("ardupilot_methodic_configurator.frontend_tkinter_parameter_editor.plugin_factory") as mock_factory,
            patch(
                "ardupilot_methodic_configurator.frontend_tkinter_parameter_editor.ttk.Label",
                return_value=MagicMock(pack=MagicMock()),
            ) as mock_label,
        ):
            mock_factory.is_registered.return_value = True
            mock_factory.create.return_value = None
            parameter_editor_window._load_plugin(parent_frame, plugin)

        assert "Failed to create plugin" in mock_label.call_args.kwargs.get("text", "")

    def test_user_gets_error_label_when_plugin_factory_raises(self, parameter_editor_window: ParameterEditorWindow) -> None:
        _ = self
        parent_frame = MagicMock()
        plugin = {"name": "explosive"}
        param_editor_mock = cast("MagicMock", parameter_editor_window.parameter_editor)
        param_editor_mock.create_plugin_data_model = MagicMock(return_value=MagicMock())

        with (
            patch("ardupilot_methodic_configurator.frontend_tkinter_parameter_editor.plugin_factory") as mock_factory,
            patch(
                "ardupilot_methodic_configurator.frontend_tkinter_parameter_editor.ttk.Label",
                return_value=MagicMock(pack=MagicMock()),
            ) as mock_label,
        ):
            mock_factory.is_registered.return_value = True
            mock_factory.create.side_effect = ValueError("kaboom")
            parameter_editor_window._load_plugin(parent_frame, plugin)

        assert "Error loading plugin" in mock_label.call_args.kwargs.get("text", "")

    def test_user_recovers_when_plugin_activation_fails(self, parameter_editor_window: ParameterEditorWindow) -> None:
        parent_frame = MagicMock()
        plugin = {"name": "stubborn"}
        param_editor_mock = cast("MagicMock", parameter_editor_window.parameter_editor)
        param_editor_mock.create_plugin_data_model = MagicMock(return_value=MagicMock())
        plugin_view = MagicMock()
        plugin_view.pack = MagicMock()
        plugin_view.destroy = MagicMock()
        plugin_view.on_activate.side_effect = TypeError("boom")

        with patch("ardupilot_methodic_configurator.frontend_tkinter_parameter_editor.plugin_factory") as mock_factory:
            mock_factory.is_registered.return_value = True
            mock_factory.create.return_value = plugin_view
            parameter_editor_window._load_plugin(parent_frame, plugin)

        plugin_view.on_activate.assert_called_once()
        plugin_view.destroy.assert_called_once()
        assert parameter_editor_window.current_plugin_view is None

    def test_user_confirms_parameter_file_change_refreshes_ui(
        self, parameter_editor_window: ParameterEditorWindow, parameter_editor: MagicMock
    ) -> None:
        """
        User confirms switching to the next parameter file to continue configuration.

        GIVEN: A different parameter file is available in the combobox
        WHEN: The user accepts the workflow prompt
        THEN: Pending edits are saved and the UI refreshes with the new file
        """
        parameter_editor.current_file = "00_previous.param"
        parameter_editor.handle_param_file_change_workflow.return_value = ("01_initial.param", True)

        with (
            patch.object(parameter_editor_window, "write_changes_to_intermediate_parameter_file") as mock_write,
            patch.object(parameter_editor_window, "repopulate_parameter_table") as mock_repopulate,
            patch.object(parameter_editor_window, "_update_plugin_layout") as mock_plugin_layout,
            patch.object(parameter_editor_window, "_update_skip_button_state") as mock_skip_state,
        ):
            parameter_editor_window.on_param_file_combobox_change(None)

        mock_write.assert_called_once()
        parameter_editor.handle_param_file_change_workflow.assert_called_once()
        doc_frame = cast("MagicMock", parameter_editor_window.documentation_frame)
        doc_frame.refresh_documentation_labels.assert_called_once()
        doc_frame.update_why_why_now_tooltip.assert_called_once()
        mock_plugin_layout.assert_called_once_with(parameter_editor.get_plugin.return_value, force_reload=True)
        mock_repopulate.assert_called_once_with()
        mock_skip_state.assert_called_once()

    def test_user_cancels_parameter_file_change_closes_application(
        self, parameter_editor_window: ParameterEditorWindow, parameter_editor: MagicMock
    ) -> None:
        """
        User can cancel the workflow when switching files.

        GIVEN: The workflow indicates the user chose to close the window
        WHEN: The combobox change handler runs
        THEN: The application quits without refreshing the table
        """
        parameter_editor.current_file = "00_previous.param"
        parameter_editor.handle_param_file_change_workflow.return_value = ("01_initial.param", False)

        with patch.object(parameter_editor_window, "repopulate_parameter_table") as mock_repopulate:
            ui_sys_exit = cast("MagicMock", parameter_editor_window.ui.sys_exit)
            ui_sys_exit.side_effect = SystemExit
            with pytest.raises(SystemExit):
                parameter_editor_window.on_param_file_combobox_change(None)

        root_mock = cast("MagicMock", parameter_editor_window.root)
        root_mock.quit.assert_called_once()
        ui_sys_exit.assert_called_once_with(0)
        mock_repopulate.assert_not_called()


class TestCopyFlightControllerValues:
    """Cover the copy-from-flight-controller workflows and dialog helpers."""

    def test_user_handles_dialog_choice_helper(self, parameter_editor_window: ParameterEditorWindow) -> None:
        result: list[str | bool] = []
        dialog = MagicMock()

        parameter_editor_window._handle_dialog_choice(result, dialog, choice=True)

        assert result == [True]
        dialog.destroy.assert_called_once()

    def test_user_opens_copy_dialog_and_runs_workflow(self, parameter_editor_window: ParameterEditorWindow) -> None:
        parameter_editor = cast("MagicMock", parameter_editor_window.parameter_editor)

        def fake_workflow(
            selected_file: str,
            ask_user_choice: Callable[[str, str, list[str]], str | bool],
            show_info: Callable[[str, str], None],
        ) -> str | bool:
            assert selected_file == "01_initial.param"
            assert show_info is parameter_editor_window.ui.show_info
            return ask_user_choice("Title", "Message", ["Close", "Yes", "No"])

        parameter_editor.handle_copy_fc_values_workflow.side_effect = fake_workflow
        dialog = MagicMock()
        dialog.withdraw = MagicMock()
        dialog.transient = MagicMock()
        dialog.title = MagicMock()
        dialog.resizable = MagicMock()
        dialog.protocol = MagicMock()
        dialog.pack = MagicMock()
        dialog.grab_set = MagicMock()
        dialog.deiconify = MagicMock()
        dialog.update_idletasks = MagicMock()
        dialog.winfo_width.return_value = 200
        dialog.winfo_height.return_value = 100
        dialog.bind = MagicMock()

        message_label = MagicMock()
        message_label.pack = MagicMock()
        link_label = MagicMock()
        link_label.pack = MagicMock()
        link_label.bind = MagicMock()
        button_frame = MagicMock()
        button_frame.pack = MagicMock()
        close_button = MagicMock()
        close_button.pack = MagicMock()
        close_button.focus_set = MagicMock()
        yes_button = MagicMock()
        yes_button.pack = MagicMock()
        no_button = MagicMock()
        no_button.pack = MagicMock()

        parameter_editor_window.root.winfo_rootx = MagicMock(return_value=10)
        parameter_editor_window.root.winfo_rooty = MagicMock(return_value=20)
        parameter_editor_window.root.winfo_width = MagicMock(return_value=800)
        parameter_editor_window.root.winfo_height = MagicMock(return_value=600)
        wait_window_mock = MagicMock()
        parameter_editor_window.root.wait_window = wait_window_mock

        with (
            patch(
                "ardupilot_methodic_configurator.frontend_tkinter_parameter_editor.tk.Toplevel",
                return_value=dialog,
            ),
            patch(
                "ardupilot_methodic_configurator.frontend_tkinter_parameter_editor.tk.Label",
                side_effect=[message_label, link_label],
            ),
            patch(
                "ardupilot_methodic_configurator.frontend_tkinter_parameter_editor.tk.Frame",
                return_value=button_frame,
            ),
            patch(
                "ardupilot_methodic_configurator.frontend_tkinter_parameter_editor.tk.Button",
                side_effect=[close_button, yes_button, no_button],
            ),
        ):
            result = parameter_editor_window._should_copy_fc_values_to_file("01_initial.param")

        assert result == "close"
        parameter_editor.handle_copy_fc_values_workflow.assert_called_once()
        wait_window_mock.assert_called_once_with(dialog)


# ============================== PROGRESS AND DOWNLOADS ==============================


class TestProgressIndicators:
    """Validate progress reporting behaviours for downloads and stage tracking."""

    def test_user_updates_stage_progress_bar_from_filename(self, editor_factory, parameter_editor) -> None:
        """
        User sees the stage progress bar advance when selecting numbered files.

        GIVEN: Configuration phases are enabled
        WHEN: A file prefixed with a step number is selected
        THEN: The progress bar receives the extracted step number
        """
        parameter_editor.configuration_phases.return_value = True
        editor = editor_factory()

        editor._update_progress_bar_from_file("05_stage.param")

        editor.stage_progress_bar.update_progress.assert_called_once_with(5)

    def test_user_gets_feedback_when_filename_prefix_is_invalid(self, editor_factory, parameter_editor) -> None:
        """
        User receives logging feedback when filenames lack numeric prefixes.

        GIVEN: Stage progress tracking is enabled
        WHEN: The selected filename does not start with digits
        THEN: No update occurs and an error is logged
        """
        parameter_editor.configuration_phases.return_value = True
        editor = editor_factory()

        with patch("ardupilot_methodic_configurator.frontend_tkinter_parameter_editor.logging_error") as mock_log:
            editor._update_progress_bar_from_file("invalid_name.param")

        editor.stage_progress_bar.update_progress.assert_not_called()
        mock_log.assert_called_once()

    def test_user_downloads_fc_parameters_with_progress_feedback(self, editor_factory, parameter_editor) -> None:
        """
        User sees a progress window while downloading flight controller parameters.

        GIVEN: The download workflow accepts a progress callback factory
        WHEN: The user initiates the download
        THEN: A progress window is created, passed to the workflow, and cleaned up
        """
        editor = editor_factory()
        editor.on_param_file_combobox_change = MagicMock()

        progress_instance = MagicMock()
        progress_instance.update_progress_bar = MagicMock()
        editor.ui.create_progress_window = MagicMock(return_value=progress_instance)

        editor.download_flight_controller_parameters(redownload=False)

        parameter_editor.download_flight_controller_parameters.assert_called_once_with(ANY, response_timeout=None)
        progress_instance.destroy.assert_called_once()
        editor.on_param_file_combobox_change.assert_called_once_with(None, forced=True)

    def test_user_skips_table_refresh_when_redownloading(self, editor_factory, parameter_editor) -> None:
        """
        User can re-download parameters without forcing a table refresh.

        GIVEN: The user re-downloads parameters for troubleshooting
        WHEN: The redownload flag is enabled
        THEN: The parameter table refresh is skipped
        """
        editor = editor_factory()
        editor.on_param_file_combobox_change = MagicMock()

        progress_instance = MagicMock()
        progress_instance.update_progress_bar = MagicMock()
        editor.ui.create_progress_window = MagicMock(return_value=progress_instance)

        editor.download_flight_controller_parameters(redownload=True)

        parameter_editor.download_flight_controller_parameters.assert_called_once_with(ANY, response_timeout=None)
        editor.on_param_file_combobox_change.assert_not_called()
        progress_instance.destroy.assert_called_once()


# ============================== TABLE REFRESH ==============================


class TestTableRefresh:
    """Cover interactions that rebuild the parameter table."""

    def test_user_toggles_show_only_changes_checkbox(self, parameter_editor_window: ParameterEditorWindow) -> None:
        """
        User refreshes the table when the "show only changed" checkbox toggles.

        GIVEN: The checkbox is interacted with
        WHEN: The handler executes
        THEN: The table is repopulated without forcing a disk read
        """
        with patch.object(parameter_editor_window, "repopulate_parameter_table") as mock_repopulate:
            parameter_editor_window.on_show_only_changed_checkbox_change()

        mock_repopulate.assert_called_once_with()

    def test_user_repopulates_table_for_selected_file(self, editor_factory, parameter_editor) -> None:
        """
        User can repopulate the table for the active file.

        GIVEN: A parameter file is already selected
        WHEN: The repopulate helper runs
        THEN: The table receives the expected arguments
        """
        editor = editor_factory()
        parameter_editor.current_file = "06_table.param"

        editor.repopulate_parameter_table()

        show_only_flag = editor.show_only_differences.get()
        editor.parameter_editor_table.repopulate_table.assert_called_once_with(
            show_only_flag,
            editor.gui_complexity,
        )


# ============================== UPLOAD WORKFLOWS ==============================


class TestParameterUploads:
    """Validate user-facing behaviours while uploading parameters."""

    def test_user_selects_external_parameter_file_for_preview(self, parameter_editor_window: ParameterEditorWindow) -> None:
        """A selected external file is loaded and shown without changing the current AMC step."""
        parameters = {"ROLL_P": MagicMock()}
        parameter_editor_window.ui.askopenfilename = MagicMock(return_value="C:/tmp/tune.parm")
        parameter_editor_window.parameter_editor.load_external_parameter_file.return_value = parameters

        with patch(
            "ardupilot_methodic_configurator.frontend_tkinter_parameter_editor.ParameterFileUploadWindow"
        ) as upload_window:
            parameter_editor_window.on_compare_and_upload_parameter_file_click()

        parameter_editor_window.ui.askopenfilename.assert_called_once_with(
            title="Select an ArduPilot parameter file",
            filetypes=[("ArduPilot parameter files", "*.parm *.param"), ("All files", "*.*")],
        )
        parameter_editor_window.parameter_editor.load_external_parameter_file.assert_called_once_with("C:/tmp/tune.parm")
        upload_window.assert_called_once_with(parameter_editor_window, "C:/tmp/tune.parm", parameters)

    def test_external_parameter_file_parse_error_is_reported(self, parameter_editor_window: ParameterEditorWindow) -> None:
        """Invalid external files produce an error and do not open the preview."""
        parameter_editor_window.ui.askopenfilename = MagicMock(return_value="C:/tmp/bad.param")
        parameter_editor_window.parameter_editor.load_external_parameter_file.side_effect = ValueError("bad value")

        with patch(
            "ardupilot_methodic_configurator.frontend_tkinter_parameter_editor.ParameterFileUploadWindow"
        ) as upload_window:
            parameter_editor_window.on_compare_and_upload_parameter_file_click()

        parameter_editor_window.ui.show_error.assert_called_once_with("Parameter file error", "bad value")
        upload_window.assert_not_called()

    def test_user_uploads_selected_parameters_when_fc_ready(self, parameter_editor_window: ParameterEditorWindow) -> None:
        """
        User uploads selected parameters when a flight controller connection is available.

        GIVEN: Parameters are selected and FC parameters were downloaded
        WHEN: The upload button is pressed
        THEN: The selected values are uploaded and the workflow advances
        """
        selected_params = {"ROLL_P": 0.2}
        parameter_editor_window.parameter_editor.fc_parameters.clear()
        parameter_editor_window.parameter_editor.fc_parameters.update({"ROLL_P": 0.1})

        with (
            patch.object(
                parameter_editor_window.parameter_editor_table,
                "get_upload_selected_params",
                return_value=selected_params,
            ),
            patch.object(parameter_editor_window, "write_changes_to_intermediate_parameter_file") as mock_write,
            patch.object(parameter_editor_window, "upload_selected_params") as mock_upload,
            patch.object(parameter_editor_window, "on_skip_click") as mock_skip,
            patch.object(
                parameter_editor_window.parameter_editor,
                "ensure_upload_preconditions",
                return_value=True,
            ) as mock_preconditions,
        ):
            parameter_editor_window.on_upload_selected_click()

        mock_preconditions.assert_called_once_with(
            selected_params,
            parameter_editor_window.ui.show_warning,
        )
        mock_write.assert_called_once()
        mock_upload.assert_called_once_with(selected_params)
        mock_skip.assert_called_once()

    def test_user_uploads_selected_parameters_and_stays_on_current_file(
        self, parameter_editor_window: ParameterEditorWindow
    ) -> None:
        """The stay variant uploads selected values without advancing to another parameter file."""
        selected_params = {"ROLL_P": 0.2}

        with (
            patch.object(
                parameter_editor_window.parameter_editor_table,
                "get_upload_selected_params",
                return_value=selected_params,
            ),
            patch.object(parameter_editor_window, "write_changes_to_intermediate_parameter_file") as mock_write,
            patch.object(parameter_editor_window, "upload_selected_params", return_value=True) as mock_upload,
            patch.object(parameter_editor_window, "_continue_to_analyse") as mock_continue,
            patch.object(parameter_editor_window, "repopulate_parameter_table") as mock_repopulate,
            patch.object(
                parameter_editor_window.parameter_editor,
                "ensure_upload_preconditions",
                return_value=True,
            ) as mock_preconditions,
            patch.object(parameter_editor_window, "on_skip_click") as mock_skip,
        ):
            parameter_editor_window.on_upload_selected_and_stay_click()

        mock_preconditions.assert_called_once_with(
            selected_params,
            parameter_editor_window.ui.show_warning,
        )
        mock_write.assert_called_once()
        mock_upload.assert_called_once_with(selected_params)
        mock_continue.assert_called_once()
        mock_repopulate.assert_called_once()
        mock_skip.assert_not_called()

    @pytest.mark.parametrize("upload_button", ["on_upload_selected_click", "on_upload_selected_and_stay_click"])
    def test_user_sees_refreshed_fc_values_on_the_same_step_after_canceling_upload_retry(
        self, parameter_editor_window: ParameterEditorWindow, upload_button: str
    ) -> None:
        """
        Redraw the current step when the upload does not complete.

        GIVEN: The user uploads parameter changes with automatic skipping enabled
        WHEN: The upload reports failure after the user cancels a retry
        THEN: The table redraws without advancing the current step
        """
        window = parameter_editor_window
        window.parameter_editor_table.options.skip_when_no_differences = True
        window.parameter_editor.current_file = "01_setup.param"

        def repopulate_table_without_skipping(_show_only_differences: bool, _gui_complexity: str) -> None:
            assert window.parameter_editor_table.options.skip_when_no_differences is False

        with (
            patch.object(window.parameter_editor_table, "get_upload_selected_params", return_value={"ROLL_P": 0.2}),
            patch.object(window.parameter_editor, "ensure_upload_preconditions", return_value=True),
            patch.object(window, "write_changes_to_intermediate_parameter_file"),
            patch.object(window, "upload_selected_params", return_value=False),
            patch.object(
                window.parameter_editor_table, "repopulate_table", side_effect=repopulate_table_without_skipping
            ) as repopulate,
            patch.object(window, "on_skip_click") as skip,
        ):
            getattr(window, upload_button)()

        repopulate.assert_called_once()
        skip.assert_not_called()
        assert window.parameter_editor.current_file == "01_setup.param"
        assert window.parameter_editor_table.options.skip_when_no_differences is True

    def test_user_receives_warning_when_no_fc_connection(self, parameter_editor_window: ParameterEditorWindow) -> None:
        """
        User receives feedback when attempting an upload without FC data.

        GIVEN: Parameters are selected but no FC parameters were downloaded
        WHEN: The upload button is pressed
        THEN: A warning dialog is shown and no upload occurs
        """
        selected_params = {"ROLL_P": 0.2}
        with (
            patch.object(
                parameter_editor_window.parameter_editor_table,
                "get_upload_selected_params",
                return_value=selected_params,
            ),
            patch.object(parameter_editor_window, "upload_selected_params") as mock_upload,
            patch.object(parameter_editor_window, "on_skip_click") as mock_skip,
            patch.object(
                parameter_editor_window.parameter_editor,
                "ensure_upload_preconditions",
                return_value=False,
            ) as mock_preconditions,
        ):
            parameter_editor_window.on_upload_selected_click()

        mock_preconditions.assert_called_once_with(
            selected_params,
            parameter_editor_window.ui.show_warning,
        )
        mock_upload.assert_not_called()
        mock_skip.assert_called_once()

    def test_user_receives_warning_when_no_parameters_selected(self, parameter_editor_window: ParameterEditorWindow) -> None:
        """
        User is notified when attempting to upload without selecting parameters.

        GIVEN: No parameters are marked for upload
        WHEN: The upload button is pressed
        THEN: A warning dialog appears and the workflow is not executed
        """
        with (
            patch.object(
                parameter_editor_window.parameter_editor_table,
                "get_upload_selected_params",
                return_value={},
            ),
            patch.object(parameter_editor_window, "upload_selected_params") as mock_upload,
            patch.object(parameter_editor_window, "on_skip_click") as mock_skip,
            patch.object(
                parameter_editor_window.parameter_editor,
                "ensure_upload_preconditions",
                return_value=False,
            ) as mock_preconditions,
        ):
            parameter_editor_window.on_upload_selected_click()

        mock_preconditions.assert_called_once_with(
            {},
            parameter_editor_window.ui.show_warning,
        )
        mock_upload.assert_not_called()
        mock_skip.assert_called_once()

    def test_user_runs_upload_workflow_with_progress_cleanup(self, editor_factory, parameter_editor: MagicMock) -> None:
        """
        User sees progress feedback during parameter uploads and windows are cleaned up.

        GIVEN: The upload workflow requests restart/reconnect and download callbacks
        WHEN: The callbacks are invoked by the workflow
        THEN: Progress windows expose update callables and are destroyed afterwards
        """
        editor = editor_factory()
        selected_params = {"ROLL_P": 0.2}

        created_windows: list[MagicMock] = []

        def _progress_window_factory(*_args, **_kwargs) -> MagicMock:
            window = MagicMock()
            window.update_progress_bar = MagicMock()
            created_windows.append(window)
            return window

        def _workflow(
            _selected: dict[str, float],
            *,
            get_upload_progress_callback: Callable[[], Callable],
            get_connection_progress_callback: Callable[[], Callable],
            get_download_progress_callback: Callable[[], Callable],
            **_ignored: object,
        ) -> None:
            upload_cb = get_upload_progress_callback()
            connection_cb = get_connection_progress_callback()
            download_cb = get_download_progress_callback()
            upload_cb(0, 1)
            connection_cb(10, 100)
            connection_cb(30, 100)
            download_cb(3, 4)

        parameter_editor.upload_selected_params_workflow.side_effect = _workflow

        editor.ui.create_progress_window = MagicMock(side_effect=_progress_window_factory)

        editor.upload_selected_params(selected_params)

        parameter_editor.upload_selected_params_workflow.assert_called_once_with(
            selected_params,
            ask_confirmation=ANY,
            ask_retry_cancel=ANY,
            show_error=ANY,
            get_upload_progress_callback=ANY,
            get_connection_progress_callback=ANY,
            get_download_progress_callback=ANY,
        )
        assert all(window.destroy.called for window in created_windows)

    def test_ui_services_upload_params_with_progress_handles_exceptions(
        self, editor_factory, parameter_editor: MagicMock
    ) -> None:
        """
        UI services properly handle exceptions during parameter upload.

        GIVEN: The upload workflow raises an exception
        WHEN: upload_params_with_progress is called
        THEN: Progress windows should still be cleaned up
        AND: Exception should propagate to caller
        """
        editor = editor_factory()

        # Mock progress windows
        reset_window = MagicMock()
        download_window = MagicMock()

        def fake_progress_window(_parent, title: str, *_args, **_kwargs) -> MagicMock:
            if "Reset" in title:
                return reset_window
            return download_window

        editor.ui.create_progress_window = MagicMock(side_effect=fake_progress_window)

        # Mock workflow that raises exception
        def failing_workflow(*_args, **_kwargs) -> None:
            msg = "Upload failed"
            raise RuntimeError(msg)

        parameter_editor.upload_selected_params_workflow = MagicMock(side_effect=failing_workflow)

        # Act & Assert: Exception is raised but cleanup happens
        with pytest.raises(RuntimeError, match="Upload failed"):
            editor.ui.upload_params_with_progress(
                editor.root,
                parameter_editor.upload_selected_params_workflow,
                {"PARAM1": 1.0},
            )

        # Verify cleanup happened - windows are only created if callbacks are invoked
        # Since workflow fails immediately, no callbacks are invoked, so no windows created
        assert len([w for w in [reset_window, download_window] if w.destroy.called]) == 0

    def test_upload_params_with_progress_only_creates_windows_when_callbacks_invoked(
        self, editor_factory, parameter_editor: MagicMock
    ) -> None:
        """
        Progress windows are only created when workflow invokes the factory callbacks.

        GIVEN: An upload workflow that may or may not need reset/download
        WHEN: The workflow only calls one of the progress factory callbacks
        THEN: Only that progress window should be created
        """
        editor = editor_factory()

        created_windows = []

        def track_window_creation(*_args, **_kwargs) -> MagicMock:
            window = MagicMock()
            created_windows.append(window)
            return window

        editor.ui.create_progress_window = MagicMock(side_effect=track_window_creation)

        # Mock workflow that only uses download progress (no restart needed)
        def workflow_without_reset(_params, **kwargs) -> None:
            # Don't call get_connection_progress_callback
            download_cb = kwargs["get_download_progress_callback"]()
            download_cb(50, 100)

        parameter_editor.upload_selected_params_workflow = MagicMock(side_effect=workflow_without_reset)

        # Act: Upload without reset
        editor.ui.upload_params_with_progress(
            editor.root,
            parameter_editor.upload_selected_params_workflow,
            {"PARAM1": 1.0},
        )

        # Assert: Only one window created (download, not restart/reconnect)
        assert len(created_windows) == 1


# ============================== FILE DOWNLOADS ==============================


@pytest.mark.parametrize("operation", ["upload", "reset", "download"])
@pytest.mark.parametrize("fails", [False, True], ids=["success", "failure"])
def test_sequoia_parameter_workflows_keep_tk_callbacks_on_the_ui_thread(  # pylint: disable=too-many-locals,too-many-statements # noqa: PLR0915
    parameter_editor_window: ParameterEditorWindow,
    root: tk.Tk,
    monkeypatch: pytest.MonkeyPatch,
    operation: str,
    fails: bool,
) -> None:
    """
    Blocking parameter workflows leave Tk free to deliver timers and dialogs.

    GIVEN: Sequoia rendering and a parameter upload, reset or download
    WHEN: A worker reports progress, opens dialogs, and succeeds or fails
    THEN: All UI callbacks stay on Tk, windows are cleaned up, and results propagate
    """
    editor = parameter_editor_window
    editor.root = root
    ui_thread = get_ident()
    heartbeat = Event()
    root.after(0, heartbeat.set)
    monkeypatch.setattr(parameter_editor_module, "is_macos_sequoia_or_older", lambda: True)
    monkeypatch.setattr(tk.Misc, "update", lambda _self: None)
    monkeypatch.setattr(tk.Misc, "update_idletasks", lambda _self: None)
    created: list[MagicMock] = []
    rendered: list[tuple[int, int]] = []

    def render(current: int, total: int, *_message: str) -> None:
        assert get_ident() == ui_thread
        rendered.append((current, total))

    def destroy() -> None:
        assert get_ident() == ui_thread

    def create_window(*_args: object, **_kwargs: object) -> MagicMock:
        assert get_ident() == ui_thread
        window = MagicMock()
        window.update_progress_bar.side_effect = render
        window.update_progress_bar_with_message.side_effect = render
        window.destroy.side_effect = destroy
        created.append(window)
        return window

    def show_dialog(*_args: str) -> bool:
        assert get_ident() == ui_thread
        assert rendered
        return True

    editor.ui.create_progress_window = create_window
    editor.ui.ask_yesno = show_dialog
    editor.ui.ask_retry_cancel = show_dialog
    editor.ui.show_error = show_dialog

    def workflow(*args: object, **kwargs: object) -> object:
        assert get_ident() != ui_thread
        assert heartbeat.wait(2)
        if operation == "upload":
            for name in ("get_upload_progress_callback", "get_connection_progress_callback", "get_download_progress_callback"):
                report = cast("Callable", kwargs[name])()
                report(50, 100)
            assert cast("Callable", kwargs["ask_confirmation"])("Confirm", "Continue?")
            assert cast("Callable", kwargs["ask_retry_cancel"])("Retry", "Continue?")
            cast("Callable", kwargs["show_error"])("Error", "Example")
        elif operation == "reset":
            cast("Callable", args[1])(50, 100)
            cast("Callable", args[2])()(50, 100)
            cast("Callable", args[0])("Error", "Example")
        else:
            cast("Callable", args[0])()(50, 100)
        if fails:
            message = "transport failed"
            raise RuntimeError(message)
        return ({"TEST": 1}, {}) if operation == "download" else True

    def run() -> object:
        if operation == "upload":
            return editor.ui.upload_params_with_progress(root, workflow, {"TEST": 1})
        if operation == "reset":
            return editor.ui.reset_all_parameters_to_default_with_progress(root, workflow)
        cast("MagicMock", editor.parameter_editor).download_flight_controller_parameters.side_effect = workflow
        return editor.download_flight_controller_parameters(redownload=True)

    if fails:
        with pytest.raises(RuntimeError, match="transport failed"):
            run()
    else:
        assert run() == (({"TEST": 1}, {}) if operation == "download" else True)
    assert len(rendered) == len(created)
    assert len(created) == {"upload": 3, "reset": 2, "download": 1}[operation]
    for window in created:
        window.destroy.assert_called_once()
    assert editor._param_download_progress_window is None


class TestFlightLogDownloads:  # pylint: disable=too-few-public-methods
    """Keep one file-browser entry point for flight-log downloads."""

    def test_old_synchronous_log_handler_is_retired(self) -> None:
        """The legacy handler must not compete with the browser's async action."""
        assert not hasattr(ParameterEditorWindow, "on_download_last_flight_log_click")


# ============================== PERSISTENCE AND EXIT ==============================


class TestPersistenceAndExit:
    """Cover persistence helpers and graceful shutdown."""

    def test_user_writes_changes_to_intermediate_file(self, editor_factory, parameter_editor: MagicMock) -> None:
        """
        User persists staged changes to the intermediate parameter file.

        GIVEN: The annotate checkbox state is available
        WHEN: The user saves pending changes
        THEN: The parameter editor data model workflow receives the annotate flag and confirmation callback
        """
        editor = editor_factory()
        editor.annotate_params_into_files.get.return_value = True

        editor.ui.ask_yesno = MagicMock()
        editor.write_changes_to_intermediate_parameter_file()

        annotate_flag = editor.annotate_params_into_files.get()
        parameter_editor.handle_write_changes_workflow.assert_called_once_with(
            annotate_flag,
            editor.ui.ask_yesno,
        )

    def test_user_closes_application_after_saving_changes(self, parameter_editor_window: ParameterEditorWindow) -> None:
        """
        User closes the window after ensuring changes are saved.

        GIVEN: Focus rests on the parameter table
        WHEN: The user requests to close the application
        THEN: The focus widget is notified, changes are written, and Tk quits
        """
        focus_widget = MagicMock()

        with (
            patch.object(parameter_editor_window.parameter_editor_table.view_port, "focus_get", return_value=focus_widget),
            patch.object(parameter_editor_window, "write_changes_to_intermediate_parameter_file") as mock_write,
            patch.object(parameter_editor_window.root, "quit") as mock_quit,
        ):
            parameter_editor_window.close_connection_and_quit()

        focus_widget.event_generate.assert_called_once_with("<FocusOut>", when="now")
        mock_write.assert_called_once()
        mock_quit.assert_called_once()

    def test_user_can_close_application_during_other_navigation_locks(
        self, parameter_editor_window: ParameterEditorWindow
    ) -> None:
        """Calibration and diagnostics locks still allow saving and closing the application."""
        editor = parameter_editor_window
        editor.navigation_lock.acquire(self)
        with patch.object(editor, "_commit_focused_edit_and_offer_save") as save:
            editor.close_connection_and_quit()
        save.assert_called_once_with()
        editor.root.quit.assert_called_once_with()

    @pytest.mark.parametrize("save_result", [True, False])
    def test_user_hands_off_after_being_offered_to_save_changes(
        self, parameter_editor_window: ParameterEditorWindow, save_result: bool
    ) -> None:
        """The handoff proceeds after the user accepts or declines the optional save prompt."""
        events: list[str] = []
        focus_widget = MagicMock()
        focus_widget.event_generate.side_effect = lambda *_args, **_kwargs: events.append("commit focused edit")
        with (
            patch.object(parameter_editor_window.parameter_editor_table.view_port, "focus_get", return_value=focus_widget),
            patch.object(
                parameter_editor_window.parameter_editor,
                "handle_write_changes_workflow",
                side_effect=lambda *_args: (events.append("offer save"), save_result)[1],
            ),
            patch.object(parameter_editor_window.root, "destroy", side_effect=lambda: events.append("destroy window")),
            patch.object(
                parameter_editor_window.root,
                "mainloop",
                side_effect=parameter_editor_window.on_edit_vehicle_components_click,
            ),
        ):
            assert parameter_editor_window.run() is ParameterEditorAction.EDIT_COMPONENTS

        assert events == ["commit focused edit", "offer save", "destroy window"]
        focus_widget.event_generate.assert_called_once_with("<FocusOut>", when="now")

    def test_component_editor_handoff_is_refused_while_file_browser_is_open(
        self, parameter_editor_window: ParameterEditorWindow
    ) -> None:
        """The parameter editor remains alive while its non-modal browser is displayed."""
        browser_window = MagicMock()
        browser_window.root.winfo_exists.return_value = True
        parameter_editor_window._file_browser_window = browser_window

        parameter_editor_window.on_edit_vehicle_components_click()

        assert parameter_editor_window._requested_action is ParameterEditorAction.FINISHED
        parameter_editor_window.root.destroy.assert_not_called()
        parameter_editor_window.ui.show_error.assert_called_once_with(
            "File browser is open",
            "Close the flight-controller file browser before editing vehicle components.",
        )
        browser_window.root.destroy.assert_not_called()

    def test_component_editor_handoff_is_refused_while_log_analysis_is_running(
        self, parameter_editor_window: ParameterEditorWindow
    ) -> None:
        """Keep the editor open until the pending log analysis can deliver its result."""
        worker = MagicMock()
        worker.is_alive.return_value = True

        with patch(
            "ardupilot_methodic_configurator.frontend_tkinter_parameter_editor.threading.Thread",
            return_value=worker,
        ):
            parameter_editor_window._analyse_log_file("/fake/log.bin")

        parameter_editor_window.on_edit_vehicle_components_click()

        assert parameter_editor_window._requested_action is ParameterEditorAction.FINISHED
        parameter_editor_window.root.destroy.assert_not_called()
        parameter_editor_window._test_progress_windows[0].destroy.assert_not_called()  # type: ignore[attr-defined]
        parameter_editor_window.ui.show_error.assert_called_once_with(
            "Log analysis is running",
            "Wait for the flight log analysis to finish before editing vehicle components.",
        )

        worker.is_alive.return_value = False
        check_done = parameter_editor_window.root.after.call_args_list[-1].args[1]
        check_done()
        parameter_editor_window.on_edit_vehicle_components_click()

        parameter_editor_window._test_progress_windows[0].destroy.assert_called_once()  # type: ignore[attr-defined]
        assert parameter_editor_window._requested_action is ParameterEditorAction.EDIT_COMPONENTS
        parameter_editor_window.root.destroy.assert_called_once()

    def test_user_triggers_file_upload_helper_with_progress(self, editor_factory, parameter_editor: MagicMock) -> None:
        """
        User can upload the active parameter file directly to the flight controller.

        GIVEN: The upload workflow accepts confirmation, warning, and progress callbacks
        WHEN: The helper runs for the selected file
        THEN: The workflow receives the callbacks and any progress window is cleaned up
        """
        editor = editor_factory()

        progress_instance = MagicMock()
        progress_instance.update_progress_bar = MagicMock()
        editor.ui.create_progress_window = MagicMock(return_value=progress_instance)

        assert editor._should_upload_file_to_fc("01_initial.param") is True
        parameter_editor.should_upload_file_to_fc_workflow.assert_called_once()
        kwargs = parameter_editor.should_upload_file_to_fc_workflow.call_args.kwargs
        assert callable(kwargs["ask_confirmation"])
        assert callable(kwargs["show_error"])
        assert callable(kwargs["show_warning"])

        progress_instance.enable_transfer_progress.assert_called_once()
        snapshot = progress_instance.update_transfer_progress.call_args.args[0]
        assert snapshot.transferred_bytes == 10
        assert snapshot.total_bytes == 20
        assert snapshot.direction.name == "UPLOAD"
        progress_instance.destroy.assert_called_once()


class TestSkipButtonWorkflows:
    """Cover skip button behaviours and related helpers."""

    def test_user_completes_workflow_when_no_next_file(self, parameter_editor_window: ParameterEditorWindow) -> None:
        """When no next file exists, summary workflow runs and window closes."""
        param_editor_mock = cast("MagicMock", parameter_editor_window.parameter_editor)
        param_editor_mock.get_next_non_optional_file.return_value = None

        with (
            patch.object(parameter_editor_window, "write_changes_to_intermediate_parameter_file") as mock_write,
            patch.object(param_editor_mock, "write_summary_files_workflow") as mock_summary,
            patch.object(parameter_editor_window, "close_connection_and_quit") as mock_quit,
        ):
            parameter_editor_window.on_skip_click()

        mock_write.assert_called_once()
        mock_summary.assert_called_once()
        mock_quit.assert_called_once()

    def test_user_advances_to_next_file_when_available(self, parameter_editor_window: ParameterEditorWindow) -> None:
        """Skip button selects the next file when workflow returns one."""
        param_editor_mock = cast("MagicMock", parameter_editor_window.parameter_editor)
        param_editor_mock.get_next_non_optional_file.return_value = "02_next.param"
        _simulate_step_switch(param_editor_mock)

        parameter_editor_window.on_skip_click()

        param_editor_mock.handle_write_changes_workflow.assert_called_once()
        combobox_mock = cast("MagicMock", parameter_editor_window.file_selection_combobox)
        combobox_mock.set.assert_called_once_with("02_next.param")
        assert param_editor_mock.current_file == "02_next.param"

    def test_skip_button_disabled_in_simple_mode(self, parameter_editor_window: ParameterEditorWindow) -> None:
        """Simple mode with required step keeps skip button disabled when FC connected."""
        parameter_editor_window.gui_complexity = "simple"
        param_editor_mock = cast("MagicMock", parameter_editor_window.parameter_editor)
        param_editor_mock.is_configuration_step_optional.return_value = False
        param_editor_mock.is_fc_connected = True

        parameter_editor_window._update_skip_button_state()

        skip_button_mock = cast("MagicMock", parameter_editor_window.skip_button)
        skip_button_mock.configure.assert_called_once_with(state="disabled")

    def test_skip_button_enabled_for_optional_step(self, parameter_editor_window: ParameterEditorWindow) -> None:
        """Optional steps keep skip button enabled even in simple mode."""
        parameter_editor_window.gui_complexity = "simple"
        param_editor_mock = cast("MagicMock", parameter_editor_window.parameter_editor)
        param_editor_mock.is_configuration_step_optional.return_value = True
        param_editor_mock.is_fc_connected = True

        parameter_editor_window._update_skip_button_state()

        skip_button_mock = cast("MagicMock", parameter_editor_window.skip_button)
        skip_button_mock.configure.assert_called_once_with(state="normal")

    def test_user_returns_to_previous_file_when_available(self, parameter_editor_window: ParameterEditorWindow) -> None:
        """
        User can return to the preceding configuration step.

        GIVEN: The current file is not the first configuration step
        WHEN: The user clicks the previous button
        THEN: Pending edits are saved and the preceding file is selected
        """
        # Arrange
        parameter_editor_window.previous_button = MagicMock()
        combobox_mock = cast("MagicMock", parameter_editor_window.file_selection_combobox)
        combobox_mock.get.return_value = "02_current.param"
        model = cast("MagicMock", parameter_editor_window.parameter_editor)
        model.get_previous_non_optional_file.return_value = "01_first.param"
        _simulate_step_switch(model)
        model.current_file = "02_current.param"

        # Act
        parameter_editor_window.on_previous_click()

        # Assert
        model.handle_write_changes_workflow.assert_called_once()
        model.get_previous_non_optional_file.assert_any_call(
            current_file="02_current.param", gui_complexity=parameter_editor_window.gui_complexity
        )
        combobox_mock.set.assert_called_once_with("01_first.param")
        assert model.current_file == "01_first.param"

    def test_previous_button_disabled_for_first_file(self, parameter_editor_window: ParameterEditorWindow) -> None:
        """
        User cannot navigate before the first configuration step.

        GIVEN: The first parameter file is selected
        WHEN: The navigation controls refresh
        THEN: The previous button is disabled
        """
        # Arrange
        parameter_editor_window.previous_button = MagicMock()
        combobox_mock = cast("MagicMock", parameter_editor_window.file_selection_combobox)
        combobox_mock.get.return_value = "01_first.param"
        parameter_editor_window.parameter_editor.get_previous_non_optional_file.return_value = None

        # Act
        parameter_editor_window._update_previous_button_state()

        # Assert
        previous_button_mock = parameter_editor_window.previous_button
        previous_button_mock.configure.assert_called_once_with(state="disabled")

    def test_previous_navigation_skips_optional_steps_in_simple_mode(
        self, parameter_editor_window: ParameterEditorWindow
    ) -> None:
        """
        User returns to the preceding required configuration step in simple mode.

        GIVEN: The current step follows an optional configuration step
        WHEN: The user clicks the Previous button
        THEN: The editor selects the preceding required step
        """
        # Arrange (Given): Model the required step returned by simple-mode navigation.
        parameter_editor_window.gui_complexity = "simple"
        combobox_mock = cast("MagicMock", parameter_editor_window.file_selection_combobox)
        combobox_mock.get.return_value = "03_current.param"
        model = cast("MagicMock", parameter_editor_window.parameter_editor)
        model.get_previous_non_optional_file.return_value = "01_required.param"
        _simulate_step_switch(model)

        # Act (When): Navigate to the preceding configuration step.
        parameter_editor_window.on_previous_click()

        # Assert (Then): The optional step is not selected or shown.
        model.get_previous_non_optional_file.assert_called_once_with(current_file="03_current.param", gui_complexity="simple")
        model.handle_write_changes_workflow.assert_called_once()
        combobox_mock.set.assert_called_once_with("01_required.param")
        assert model.current_file == "01_required.param"


class TestExportFcParamsShortcut:
    """Test the Ctrl-E shortcut that exports FC parameters missing or different in the AMC files."""

    def test_user_presses_ctrl_e_and_the_export_is_bound_on_the_window(
        self, parameter_editor_window: ParameterEditorWindow
    ) -> None:
        """
        The shortcut is registered for both letter cases.

        GIVEN: A parameter editor window
        WHEN: Its keyboard shortcuts are bound
        THEN: Ctrl-e and Ctrl-E trigger the export handler
        """
        parameter_editor_window._bind_keyboard_shortcuts()
        bound = {call.args[0]: call.args[1] for call in parameter_editor_window.root.bind.call_args_list if call.args}

        assert bound["<Control-e>"] == parameter_editor_window.on_export_fc_params_missing_or_different_shortcut
        assert bound["<Control-E>"] == parameter_editor_window.on_export_fc_params_missing_or_different_shortcut

    def test_user_is_warned_when_fc_parameters_are_unavailable(
        self, parameter_editor_window: ParameterEditorWindow, parameter_editor: MagicMock
    ) -> None:
        """
        The export needs FC parameters.

        GIVEN: No flight controller parameters are available
        WHEN: The user presses Ctrl-E
        THEN: A warning is shown and nothing is exported
        """
        parameter_editor.has_fc_parameters = False
        parameter_editor_window.ui.show_warning = MagicMock()

        parameter_editor_window.on_export_fc_params_missing_or_different_shortcut()

        parameter_editor_window.ui.show_warning.assert_called_once()
        parameter_editor.export_fc_params_missing_or_different_up_to_current_step.assert_not_called()

    def test_user_exports_fc_parameters_for_the_current_step(
        self, parameter_editor_window: ParameterEditorWindow, parameter_editor: MagicMock
    ) -> None:
        """
        Pending edits are saved and the resulting file name is reported.

        GIVEN: FC parameters are available and the export produces a file
        WHEN: The user presses Ctrl-E
        THEN: The pending edits are saved first and the file name is shown to the user
        """
        parameter_editor.has_fc_parameters = True
        parameter_editor.export_fc_params_missing_or_different_up_to_current_step.return_value = "out_to_00_previous.param"
        parameter_editor_window.ui.show_info = MagicMock()

        parameter_editor_window.on_export_fc_params_missing_or_different_shortcut()

        parameter_editor.handle_write_changes_workflow.assert_called_once()
        parameter_editor_window.ui.show_info.assert_called_once()
        assert "out_to_00_previous.param" in parameter_editor_window.ui.show_info.call_args.args[1]

    def test_user_is_told_when_there_is_nothing_to_export(
        self, parameter_editor_window: ParameterEditorWindow, parameter_editor: MagicMock
    ) -> None:
        """
        Matching parameters produce an informational message.

        GIVEN: FC parameters match the AMC files
        WHEN: The user presses Ctrl-E
        THEN: The user is told that nothing was exported
        """
        parameter_editor.has_fc_parameters = True
        parameter_editor.export_fc_params_missing_or_different_up_to_current_step.return_value = None
        parameter_editor_window.ui.show_info = MagicMock()

        parameter_editor_window.on_export_fc_params_missing_or_different_shortcut()

        assert parameter_editor_window.ui.show_info.call_args.args[0] == "Nothing to export"

    @pytest.mark.parametrize("widget_type", [tk.Entry, ttk.Entry, tk.Text])
    def test_ctrl_e_is_left_to_text_fields_for_end_of_line(
        self,
        parameter_editor_window: ParameterEditorWindow,
        parameter_editor: MagicMock,
        tk_root: tk.Tk,
        widget_type: type[tk.Entry | tk.Text],
    ) -> None:
        """
        A writable text field keeps its normal Ctrl-E handling.

        GIVEN: FC parameters are available and a writable text field has the keyboard focus
        WHEN: The user presses Ctrl-E in the text field
        THEN: No export is started
        """
        parameter_editor.has_fc_parameters = True
        event = tk.Event()
        event.widget = widget_type(tk_root)
        try:
            parameter_editor_window.on_export_fc_params_missing_or_different_shortcut(event)
        finally:
            event.widget.destroy()

        parameter_editor.export_fc_params_missing_or_different_up_to_current_step.assert_not_called()

    def test_user_can_export_with_ctrl_e_from_a_readonly_combobox(
        self, parameter_editor_window: ParameterEditorWindow, parameter_editor: MagicMock, tk_root: tk.Tk
    ) -> None:
        """
        Ctrl-E exports while a readonly combobox has focus.

        GIVEN: FC parameters are available and a readonly combobox is focused
        WHEN: The user presses Ctrl-E
        THEN: The export is started
        """
        parameter_editor.has_fc_parameters = True
        event = tk.Event()
        event.widget = ttk.Combobox(tk_root, state="readonly")
        try:
            parameter_editor_window.on_export_fc_params_missing_or_different_shortcut(event)
        finally:
            event.widget.destroy()

        parameter_editor.export_fc_params_missing_or_different_up_to_current_step.assert_called_once_with()


class TestZipVehicleForForumHelpButton:
    """Test the 'Zip Vehicle for Forum Help' button functionality."""

    def test_user_clicks_button_and_workflow_succeeds(self, parameter_editor_window: ParameterEditorWindow) -> None:
        """Given parameter files exist, when user clicks button, then workflow executes and shows success message."""
        # Arrange
        param_editor_mock = cast("MagicMock", parameter_editor_window.parameter_editor)
        param_editor_mock.create_forum_help_zip_workflow.return_value = True

        # Act
        parameter_editor_window.on_zip_vehicle_for_forum_help_click()

        # Assert
        param_editor_mock.create_forum_help_zip_workflow.assert_called_once_with(
            show_error=parameter_editor_window.ui.show_error,
            show_info=parameter_editor_window.ui.show_info,
        )

    def test_user_clicks_button_and_workflow_fails(self, parameter_editor_window: ParameterEditorWindow) -> None:
        """Given workflow fails, when user clicks button, then error is shown to user."""
        # Arrange
        param_editor_mock = cast("MagicMock", parameter_editor_window.parameter_editor)
        param_editor_mock.create_forum_help_zip_workflow.return_value = False

        # Act
        parameter_editor_window.on_zip_vehicle_for_forum_help_click()

        # Assert - workflow was called even though it failed
        param_editor_mock.create_forum_help_zip_workflow.assert_called_once()

    def test_workflow_receives_correct_ui_callbacks(self, parameter_editor_window: ParameterEditorWindow) -> None:
        """Given button is clicked, when workflow is invoked, then correct UI callbacks are injected."""
        # Arrange
        param_editor_mock = cast("MagicMock", parameter_editor_window.parameter_editor)
        param_editor_mock.create_forum_help_zip_workflow.return_value = True

        # Act
        parameter_editor_window.on_zip_vehicle_for_forum_help_click()

        # Assert - verify the exact callbacks passed
        call_args = param_editor_mock.create_forum_help_zip_workflow.call_args
        assert call_args is not None
        assert call_args.kwargs["show_error"] == parameter_editor_window.ui.show_error
        assert call_args.kwargs["show_info"] == parameter_editor_window.ui.show_info

    def test_button_callback_is_properly_bound(self, parameter_editor_window: ParameterEditorWindow) -> None:
        """Given ParameterEditorWindow is created, when checking button, then callback is correctly bound."""
        # This tests the integration between button creation and the handler method
        # We verify the method exists and is callable
        assert hasattr(parameter_editor_window, "on_zip_vehicle_for_forum_help_click")
        assert callable(parameter_editor_window.on_zip_vehicle_for_forum_help_click)

    def test_workflow_error_handling_with_show_error(self, parameter_editor_window: ParameterEditorWindow) -> None:
        """Given workflow encounters error, when executed, then error callback is available for use."""
        # Arrange - simulate workflow calling show_error callback
        param_editor_mock = cast("MagicMock", parameter_editor_window.parameter_editor)

        def workflow_with_error(**kwargs: Callable) -> bool:
            # Simulate the workflow calling show_error
            kwargs["show_error"]("Test Error", "Error details")
            return False

        param_editor_mock.create_forum_help_zip_workflow.side_effect = workflow_with_error

        # Act
        parameter_editor_window.on_zip_vehicle_for_forum_help_click()

        # Assert - show_error was called by the workflow
        ui_mock = cast("MagicMock", parameter_editor_window.ui.show_error)
        ui_mock.assert_called_once_with("Test Error", "Error details")

    def test_workflow_success_handling_with_show_info(self, parameter_editor_window: ParameterEditorWindow) -> None:
        """Given workflow succeeds, when executed, then info callback is available for notification."""
        # Arrange - simulate workflow calling show_info callback
        param_editor_mock = cast("MagicMock", parameter_editor_window.parameter_editor)

        def workflow_with_success(**kwargs: Callable) -> bool:
            # Simulate the workflow calling show_info
            kwargs["show_info"]("Success", "Zip created successfully")
            return True

        param_editor_mock.create_forum_help_zip_workflow.side_effect = workflow_with_success

        # Act
        parameter_editor_window.on_zip_vehicle_for_forum_help_click()

        # Assert - show_info was called by the workflow
        ui_mock = cast("MagicMock", parameter_editor_window.ui.show_info)
        ui_mock.assert_called_once_with("Success", "Zip created successfully")

    def test_multiple_button_clicks_invoke_workflow_each_time(self, parameter_editor_window: ParameterEditorWindow) -> None:
        """Given button is clicked multiple times, when each click occurs, then workflow executes each time."""
        # Arrange
        param_editor_mock = cast("MagicMock", parameter_editor_window.parameter_editor)
        param_editor_mock.create_forum_help_zip_workflow.return_value = True

        # Act - click button three times
        parameter_editor_window.on_zip_vehicle_for_forum_help_click()
        parameter_editor_window.on_zip_vehicle_for_forum_help_click()
        parameter_editor_window.on_zip_vehicle_for_forum_help_click()

        # Assert - workflow was called three times
        assert param_editor_mock.create_forum_help_zip_workflow.call_count == 3


class TestStepInstructionsPopupWorkflows:
    """Cover the step instructions popup behaviors when navigating files."""

    def test_deferred_file_change_transfers_after_copy_decision_and_before_instructions(
        self, parameter_editor_window: ParameterEditorWindow
    ) -> None:
        """
        A deferred file change finishes in the order: copy decision, file transfer, then instructions.

        GIVEN: A file change whose FC copy decision was deferred until the parameter presence check completed
        WHEN: The presence check finishes and the user keeps the FC values
        THEN: The file is transferred after the copy decision
        AND: The step instructions are shown only after the transfer
        """
        editor = parameter_editor_window
        param_editor_mock = cast("MagicMock", editor.parameter_editor)
        param_editor_mock.get_instructions_popup.return_value = {"type": "info", "msg": "Test info message"}
        _simulate_step_switch(param_editor_mock)
        events: list[str] = []
        editor._pending_fc_value_copy_file = "01_first.param"

        with (
            patch.object(editor, "_queue_parameter_presence_check", return_value=True),
            patch.object(editor, "_should_copy_fc_values_to_file", side_effect=lambda _f: events.append("copy") or True),
            patch.object(editor, "_should_upload_file_to_fc", return_value=True),
            patch.object(editor, "repopulate_parameter_table"),
        ):
            param_editor_mock.complete_param_file_change.side_effect = lambda *_args: events.append("transfer")
            cast("MagicMock", editor.ui.show_info).side_effect = lambda *_args: events.append("instructions")
            editor.navigate_to_step("01_first.param")
            editor._finish_parameter_presence_check()

        assert events == ["copy", "transfer", "instructions"]

    def test_skipped_step_does_not_show_next_step_instructions_before_its_presence_check(
        self, parameter_editor_window: ParameterEditorWindow
    ) -> None:
        """
        Auto-skipping an all-equal step must not reveal the next step's instructions early.

        GIVEN: The current step's presence check finished and its table has no differences to show
        WHEN: Skipping the step starts the next step's file change and presence check
        THEN: The next step's instructions are not shown until its own presence check completes
        """
        editor = parameter_editor_window
        param_editor_mock = cast("MagicMock", editor.parameter_editor)
        param_editor_mock.get_instructions_popup.side_effect = lambda f: {"type": "info", "msg": f"instructions for {f}"}
        _simulate_step_switch(param_editor_mock)
        param_editor_mock.get_next_non_optional_file.return_value = "02_next.param"

        with (
            patch.object(editor, "_queue_parameter_presence_check", return_value=True),
            patch.object(editor, "_release_parameter_presence_access"),
            patch.object(editor, "_update_plugin_layout"),
            patch.object(editor, "repopulate_parameter_table", side_effect=editor.on_skip_click) as render,
        ):
            editor.navigate_to_step("01_current.param")
            editor._finish_parameter_presence_check()
            show_info = cast("MagicMock", editor.ui.show_info)
            show_info.assert_not_called()
            assert param_editor_mock.current_file == "02_next.param"

            render.side_effect = None
            editor._finish_parameter_presence_check()

        show_info.assert_called_once_with("Step Instructions", "instructions for 02_next.param")

    def test_user_sees_info_popup_when_instructions_exist(self, parameter_editor_window: ParameterEditorWindow) -> None:
        """
        User receives an informational popup for steps with info instructions.

        GIVEN: Instructions exist with type 'info'
        WHEN: The parameter file changes to that step
        THEN: An info popup is displayed to the user
        """
        param_editor_mock = cast("MagicMock", parameter_editor_window.parameter_editor)
        param_editor_mock.get_instructions_popup.return_value = {"type": "info", "msg": "Test info message"}
        _simulate_step_switch(param_editor_mock)

        parameter_editor_window.on_param_file_combobox_change(None)

        ui_mock = cast("MagicMock", parameter_editor_window.ui)
        ui_mock.show_info.assert_called_once_with("Step Instructions", "Test info message")
        ui_mock.show_warning.assert_not_called()

    def test_user_sees_warning_popup_when_instructions_exist(self, parameter_editor_window: ParameterEditorWindow) -> None:
        """
        User receives a warning popup for steps with warning instructions.

        GIVEN: Instructions exist with type 'warning'
        WHEN: The parameter file changes to that step
        THEN: A warning popup is displayed to the user
        """
        param_editor_mock = cast("MagicMock", parameter_editor_window.parameter_editor)
        param_editor_mock.get_instructions_popup.return_value = {"type": "warning", "msg": "Test warning message"}
        _simulate_step_switch(param_editor_mock)

        parameter_editor_window.on_param_file_combobox_change(None)

        ui_mock = cast("MagicMock", parameter_editor_window.ui)
        ui_mock.show_warning.assert_called_once_with("Step Instructions", "Test warning message")
        ui_mock.show_info.assert_not_called()


class TestInlineComponentEditorCallbacks:
    """Tests for the inline component editor data-sync and table-refresh callback."""

    @pytest.mark.parametrize(
        ("path", "original", "edited"),
        [
            (("RC Receiver", "FC Connection", "Protocol"), "CRSF", "SRXL"),
            (("RC Receiver", "FC Connection", "Type"), "SERIAL1", "SERIAL2"),
            (("Battery", "Specifications", "Capacity mAh"), 1800, 2000),
        ],
        ids=["receiver-protocol", "receiver-connection-cascade", "numeric-component"],
    )
    def test_unchanged_component_events_do_not_refresh_but_real_edits_do(  # pylint: disable=too-many-locals,too-many-arguments,too-many-positional-arguments
        self,
        root: tk.Tk,
        parameter_editor: MagicMock,
        path: tuple[str, ...],
        original: str | int,
        generate_event: Callable[..., None],
        edited: str | int,
    ) -> None:
        """
        Opening a component dropdown does not refresh its parameter table.

        GIVEN: Offline component controls and the real component-sync operation
        WHEN: Focus changes without editing, then the user changes and restores a value
        THEN: Only real edits refresh the table, including connection/protocol cascades
        """
        data = {
            "Components": {
                "RC Receiver": {"FC Connection": {"Type": "SERIAL1", "Protocol": "CRSF"}},
                "Battery": {"Specifications": {"Capacity mAh": 1800}},
            }
        }
        protocol_path = ("RC Receiver", "FC Connection", "Protocol")
        choices = {protocol_path: ("CRSF", "SRXL"), ("RC Receiver", "FC Connection", "Type"): ("SERIAL1", "SERIAL2")}
        synchronizer = ParameterEditor.__new__(ParameterEditor)
        stored = deepcopy(data)
        synchronizer._local_filesystem = cast(
            "LocalFilesystem", SimpleNamespace(vehicle_components_fs=SimpleNamespace(data=stored))
        )
        synchronizer._config_step_processor = SimpleNamespace(variables={"vehicle_components": stored["Components"]})
        parameter_editor.update_vehicle_components.side_effect = synchronizer.update_vehicle_components
        editor = _create_editor(parameter_editor)
        editor.repopulate_parameter_table = MagicMock()
        editor._update_plugin_layout = MagicMock()
        component = ComponentEditorWindow.__new__(ComponentEditorWindow)
        component.data_model = ComponentDataModel(data, {}, VehicleComponentsJsonSchema({}))
        component.data_model.get_combobox_values_for_path = MagicMock(side_effect=lambda field: choices.get(field, ()))
        component._populating = False
        component._on_component_change = editor._on_component_data_changed
        editor.inline_component_editor = component
        container = ttk.Frame(root)
        component.entry_widgets = {protocol_path: component.add_entry_or_combobox("CRSF", container, protocol_path)}
        widget = (
            component.entry_widgets[protocol_path]
            if path == protocol_path
            else component.add_entry_or_combobox(original, container, path)
        )
        try:
            generate_event(widget, "<FocusOut>")
            editor.repopulate_parameter_table.assert_not_called()

            if isinstance(widget, ttk.Combobox):
                widget.current(widget.list_keys.index(str(edited)))
                generate_event(widget, "<<ComboboxSelected>>")
            else:
                widget.delete(0, tk.END)
                widget.insert(0, str(edited))
            generate_event(widget, "<FocusOut>")
            editor.repopulate_parameter_table.assert_called_once()
            assert stored["Components"] == component.get_component_data()["Components"]
            generate_event(widget, "<FocusOut>")
            editor.repopulate_parameter_table.assert_called_once()

            if isinstance(widget, ttk.Combobox):
                widget.current(widget.list_keys.index(str(original)))
                generate_event(widget, "<<ComboboxSelected>>")
            else:
                widget.delete(0, tk.END)
                widget.insert(0, str(original))
            generate_event(widget, "<FocusOut>")
            assert editor.repopulate_parameter_table.call_count == 2
            assert stored["Components"] == data["Components"]
            assert component.entry_widgets[protocol_path].get_selected_key() == "CRSF"
        finally:
            container.destroy()

    @pytest.mark.parametrize("plugin_name", ["rc_calibration", "battery_monitor"])
    def test_offline_component_edits_preserve_plugin_placeholder(
        self,
        parameter_editor_window: ParameterEditorWindow,
        parameter_editor: MagicMock,
        root: tk.Tk,
        caplog: pytest.LogCaptureFixture,
        plugin_name: str,
    ) -> None:
        """
        Editing components offline keeps the unavailable plugin's existing explanation.

        GIVEN: A plugin cannot load without a flight controller connection.
        WHEN: The user edits five inline component fields.
        THEN: The placeholder survives and the connection warning is logged only once.
        """
        editor = parameter_editor_window
        plugin = {"name": plugin_name, "placement": "left"}
        editor.current_plugin = plugin
        editor.current_plugin_view = None
        parameter_editor.get_plugin.return_value = plugin
        parameter_editor.create_plugin_data_model.return_value = None
        inline_editor = MagicMock()
        inline_editor.get_component_data.return_value = {"Components": {"Battery": {}}}
        editor.inline_component_editor = inline_editor
        parent = ttk.Frame(root)
        paned = MagicMock()
        paned.panes.return_value = ("plugin",)
        paned.nametowidget.return_value = parent
        editor.parameter_area_paned = paned
        try:
            with patch.object(parameter_editor_module.plugin_factory, "is_registered", return_value=True):
                editor._load_plugin(parent, plugin)
                placeholder = parent.winfo_children()[0]
                for _ in range(5):
                    editor._on_component_data_changed()

            assert parent.winfo_children() == [placeholder]
            assert editor.current_plugin_view is None
            assert sum("Plugin requires flight controller connection" in record.message for record in caplog.records) == 1
            assert parameter_editor.update_vehicle_components.call_count == 5
        finally:
            parent.destroy()

    def test_component_data_change_calls_update_and_refresh(self, parameter_editor: MagicMock) -> None:
        """
        Callback delegates sync to update_vehicle_components() and triggers a refresh.

        GIVEN: An inline component editor whose data_model contains updated component data
        WHEN: _on_component_data_changed() is called
        THEN: update_vehicle_components() is called with the editor's component dict
        AND: rebuild_current_step_parameters() is called on the data model
        AND: The parameter table is repopulated
        """
        editor = _create_editor(parameter_editor)
        editor.repopulate_parameter_table = MagicMock()
        editor._update_plugin_layout = MagicMock()
        parameter_editor.current_file = "09_esc_telemetry.param"
        parameter_editor.get_plugin.return_value = {"name": "esc_rpm_scale", "placement": "left"}

        updated_components = {"Battery": {"Specifications": {"Volt per cell max": 4.2}}}
        mock_inline_editor = MagicMock()
        mock_inline_editor.get_component_data.return_value = {"Components": updated_components}
        editor.inline_component_editor = mock_inline_editor

        editor._on_component_data_changed()

        parameter_editor.update_vehicle_components.assert_called_once_with(updated_components)
        parameter_editor.rebuild_current_step_parameters.assert_called_once()
        parameter_editor.get_plugin.assert_called_once_with("09_esc_telemetry.param")
        editor._update_plugin_layout.assert_called_once_with({"name": "esc_rpm_scale", "placement": "left"})
        editor.repopulate_parameter_table.assert_called_once()

    def test_component_data_change_returns_early_when_no_inline_editor(self, parameter_editor: MagicMock) -> None:
        """
        Callback returns immediately when the inline editor is absent.

        GIVEN: inline_component_editor is None (no inline editor active for this step)
        WHEN: _on_component_data_changed() is called
        THEN: No AttributeError is raised
        AND: rebuild_current_step_parameters() is NOT called (no data to sync)
        AND: The parameter table is NOT repopulated
        """
        editor = _create_editor(parameter_editor)
        editor.repopulate_parameter_table = MagicMock()
        editor.inline_component_editor = None

        editor._on_component_data_changed()

        parameter_editor.rebuild_current_step_parameters.assert_not_called()
        editor.repopulate_parameter_table.assert_not_called()

    def test_component_data_change_skips_refresh_when_sync_cannot_update(self, parameter_editor: MagicMock) -> None:
        """
        Callback does not refresh when component data cannot be synchronized.

        GIVEN: vehicle_components_fs.data is None (file was never loaded)
        WHEN: _on_component_data_changed() is called
        THEN: No AttributeError is raised
        AND: update_vehicle_components() is called (it handles None internally)
        AND: rebuild_current_step_parameters() is not called
        """
        editor = _create_editor(parameter_editor)
        editor.repopulate_parameter_table = MagicMock()
        parameter_editor.update_vehicle_components.return_value = False

        mock_inline_editor = MagicMock()
        mock_inline_editor.get_component_data.return_value = {"Components": {"Battery": {}}}
        editor.inline_component_editor = mock_inline_editor

        editor._on_component_data_changed()

        parameter_editor.update_vehicle_components.assert_called_once()
        parameter_editor.rebuild_current_step_parameters.assert_not_called()
        editor.repopulate_parameter_table.assert_not_called()

    def test_component_data_change_is_skipped_when_already_updating(self, parameter_editor: MagicMock) -> None:
        """
        Callback exits immediately when re-entered (e.g. widget event during repopulate).

        GIVEN: _updating_inline_editor is True (callback is already executing)
        WHEN: _on_component_data_changed() is called again
        THEN: update_vehicle_components() is NOT called a second time
        AND: rebuild_current_step_parameters() is NOT called a second time
        """
        editor = _create_editor(parameter_editor)
        editor.repopulate_parameter_table = MagicMock()

        mock_inline_editor = MagicMock()
        mock_inline_editor.get_component_data.return_value = {"Components": {"Battery": {}}}
        editor.inline_component_editor = mock_inline_editor
        editor._updating_inline_editor = True  # simulate re-entry

        editor._on_component_data_changed()

        parameter_editor.update_vehicle_components.assert_not_called()
        parameter_editor.rebuild_current_step_parameters.assert_not_called()
        editor.repopulate_parameter_table.assert_not_called()


@pytest.fixture
def monitored_editor(parameter_editor_window: ParameterEditorWindow) -> ParameterEditorWindow:
    """Supply an editor with a controllable connection monitor and no live transport."""
    editor = parameter_editor_window
    monitor = MagicMock(spec=FlightControllerReconnect)
    monitor.cancelled = Event()
    monitor.poll.return_value = True
    monitor.reconnect.return_value = ""
    editor._connection_recovery = ConnectionRecovery(
        editor.root,
        monitor,
        RecoveryCallbacks(
            reader_busy=editor._connection_reader_busy,
            can_read=lambda: editor.current_plugin_view is None,
            pause_receiver=editor._pause_connection_plugin,
            lock_controls=editor._lock_connection_plugin,
            show_status=editor._show_connection_status,
            on_recovered=editor._finish_connection_recovery,
            can_refresh=lambda: not editor.parameter_editor_table.bitmask_editor_open,
        ),
    )
    editor._connection_status = MagicMock()
    editor._file_browser_window = None
    editor.root.winfo_children.return_value = []
    editor.root.tk.call.return_value = ""
    return editor


def test_active_plugin_keeps_sole_receive_ownership(monitored_editor: ParameterEditorWindow) -> None:
    """GIVEN an active plugin, WHEN the timer runs, THEN the monitor observes without reading."""
    editor = monitored_editor
    editor.current_plugin_view = MagicMock()
    editor._connection_recovery.check()
    editor._connection_recovery._monitor.poll.assert_called_once_with(read=False)
    editor.current_plugin_view.on_suspend.assert_not_called()


@pytest.mark.parametrize("owner", ["upload", "navigation", "browser", "native_dialog", "bitmask_dialog"])
def test_other_owners_defer_connection_checks(monitored_editor: ParameterEditorWindow, owner: str) -> None:
    """GIVEN another receive owner, WHEN the timer fires, THEN no receive or reconnect operation starts."""
    editor = monitored_editor
    if owner == "upload":
        editor._connection_recovery.acquire_operation()
    elif owner == "navigation":
        editor.navigation_lock.acquire(object())
    elif owner == "browser":
        editor._file_browser_window = MagicMock()
    elif owner == "bitmask_dialog":
        cast("MagicMock", editor.parameter_editor_table).bitmask_editor_open = True
    elif owner == "native_dialog":
        editor.root.tk.call.return_value = ".__tk__messagebox"
    editor._connection_recovery.check()
    editor._connection_recovery._monitor.poll.assert_not_called()
    editor._connection_recovery._monitor.reconnect.assert_not_called()
    editor._connection_recovery._monitor.defer.assert_called_once()


def test_nested_upload_event_loop_cannot_start_monitor_reads(monitored_editor: ParameterEditorWindow) -> None:
    """GIVEN an upload pumps Tk events, WHEN its timer fires, THEN upload replies remain exclusively owned."""
    editor = monitored_editor

    def upload(*_args: object) -> bool:
        editor._connection_recovery.check()
        return True

    editor.ui.upload_params_with_progress = upload
    assert editor.upload_selected_params({})
    editor._connection_recovery._monitor.poll.assert_not_called()
    assert not editor._connection_recovery.operation_active


@pytest.mark.parametrize("fails", [False, True], ids=["success", "failure"])
def test_reset_prevents_reentry_and_restores_plugin_and_navigation(
    monitored_editor: ParameterEditorWindow, fails: bool
) -> None:
    """
    Parameter reset retains exclusive ownership while its event loop is running.

    GIVEN: An active plugin and a parameter reset that services Tk events
    WHEN: Another reset is requested during the reset, which then succeeds or raises
    THEN: Only one reset runs, and plugin reception and navigation resume afterward.
    """
    editor = monitored_editor
    plugin = MagicMock(spec=["on_suspend", "on_resume"])
    editor.current_plugin_view = plugin

    def reset(*_args: object) -> bool:
        assert editor.navigation_lock.locked
        assert editor._connection_recovery.operation_active
        plugin.on_suspend.assert_called_once()
        assert not editor.reset_all_parameters_to_default()
        editor._connection_recovery.check()
        if fails:
            message = "reset failed"
            raise RuntimeError(message)
        return True

    editor.ui.reset_all_parameters_to_default_with_progress = MagicMock(side_effect=reset)
    if fails:
        with pytest.raises(RuntimeError, match="reset failed"):
            editor.reset_all_parameters_to_default()
    else:
        assert editor.reset_all_parameters_to_default()
    editor.ui.reset_all_parameters_to_default_with_progress.assert_called_once()
    editor._connection_recovery._monitor.poll.assert_not_called()
    assert not editor.navigation_lock.locked
    assert not editor._connection_recovery.operation_active
    plugin.on_resume.assert_called_once()


def test_paused_plugin_with_buffered_heartbeat_resumes_without_reconnection(monitored_editor: ParameterEditorWindow) -> None:
    """GIVEN a plugin stopped reading, WHEN a buffered heartbeat proves liveness, THEN its state resumes unchanged."""
    editor = monitored_editor
    plugin = MagicMock(spec=["on_suspend", "on_resume"])
    editor.current_plugin_view = plugin
    editor._connection_recovery._monitor.poll.side_effect = [False, True]
    editor._connection_recovery.check()
    plugin.on_suspend.assert_called_once()
    plugin.on_resume.assert_called_once()
    editor._connection_recovery._monitor.reconnect.assert_not_called()
    assert not editor.navigation_lock.locked


@pytest.mark.parametrize("operation", ["inspector", "upload", "banner", "logs"])
def test_fc_tools_use_safety_pause_before_taking_reception(monitored_editor: ParameterEditorWindow, operation: str) -> None:
    """GIVEN an actuator plugin, WHEN an FC tool opens, THEN safety cleanup precedes the exclusive operation."""
    editor = monitored_editor
    plugin = MagicMock(spec=["on_suspend", "on_resume"])
    editor.current_plugin_view = plugin
    popup = MagicMock()

    def open_tool(*_args: object, **_kwargs: object) -> MagicMock:
        plugin.on_suspend.assert_called_once_with(PluginPauseReason.EXCLUSIVE_OPERATION)
        plugin.on_resume.assert_not_called()
        return popup

    with (
        patch.object(parameter_editor_module, "open_mavlink_inspector_window", side_effect=open_tool),
        patch.object(parameter_editor_module, "FlightControllerBannerWindow", side_effect=open_tool),
        patch.object(parameter_editor_module, "FileBrowserWindow", side_effect=open_tool),
    ):
        if operation == "inspector":
            editor.on_mavlink_inspector_click()
        elif operation == "upload":
            editor.ui.upload_params_with_progress = open_tool
            editor.upload_selected_params({})
        elif operation == "banner":
            editor.on_fc_banner_click()
        else:
            editor.on_download_bin_logs_click()
            popup.set_closed_callback.call_args.args[0]()

    plugin.on_suspend.assert_called_once_with(PluginPauseReason.EXCLUSIVE_OPERATION)
    plugin.on_resume.assert_called_once_with()


def test_connection_check_uses_passive_pause_when_available(monitored_editor: ParameterEditorWindow) -> None:
    """GIVEN an actuator plugin, WHEN checking buffered heartbeats, THEN no safety-stop command is requested."""
    editor = monitored_editor
    plugin = MagicMock(spec=["on_suspend", "on_resume"])
    editor.current_plugin_view = plugin
    editor._connection_recovery._monitor.poll.side_effect = [False, True]

    editor._connection_recovery.check()

    plugin.on_suspend.assert_called_once_with(PluginPauseReason.CONNECTION_RECOVERY)
    plugin.on_resume.assert_called_once_with()


@pytest.mark.parametrize("creation_fails", [False, True])
def test_log_browser_retains_an_explicit_lease_until_close(
    monitored_editor: ParameterEditorWindow, creation_fails: bool
) -> None:
    """GIVEN asynchronous browsing, WHEN opening returns or fails, THEN ownership follows the tool's actual lifetime."""
    editor = monitored_editor
    recovery = editor._connection_recovery
    popup = MagicMock()
    error = OSError("Browser unavailable")
    with patch.object(
        parameter_editor_module, "FileBrowserWindow", side_effect=error if creation_fails else None, return_value=popup
    ):
        if creation_fails:
            with pytest.raises(OSError, match="Browser unavailable"):
                editor.on_download_bin_logs_click()
        else:
            editor.on_download_bin_logs_click()
            assert recovery.operation_active
            popup.set_closed_callback.call_args.args[0]()
    assert not recovery.operation_active


@pytest.mark.parametrize("tool", ["preview", "export"])
def test_parameter_tool_retains_reception_until_its_root_is_destroyed(
    monitored_editor: ParameterEditorWindow, root: tk.Tk, tool: str
) -> None:
    """
    Keep asynchronous parameter tools protected independently of window visibility.

    GIVEN: A preview or export tool that does not use a modal grab
    WHEN: Its opening callback returns, a child closes, and its root is withdrawn
    THEN: It retains reception until its root closes, after which monitoring resumes
    """
    editor = monitored_editor
    recovery = editor._connection_recovery
    popup_root = tk.Toplevel(root)
    popup = SimpleNamespace(root=popup_root)
    child = ttk.Label(popup_root)
    editor.ui.askopenfilename = MagicMock(return_value="tune.param")
    try:
        with (
            patch.object(parameter_editor_module, "ParameterFileUploadWindow", return_value=popup),
            patch.object(parameter_editor_module, "ParameterExportWindow", return_value=popup),
        ):
            if tool == "preview":
                editor.on_compare_and_upload_parameter_file_click()
            else:
                editor.on_export_parameters_click()
        assert recovery.operation_active
        child.destroy()
        popup_root.withdraw()
        recovery.check()
        assert recovery.operation_active
        recovery._monitor.poll.assert_not_called()
    finally:
        popup_root.destroy()
    assert not recovery.operation_active
    recovery.check()
    recovery._monitor.poll.assert_called_once_with(read=True)


def test_overlapping_parameter_tools_release_only_their_own_lease(
    monitored_editor: ParameterEditorWindow, root: tk.Tk
) -> None:
    """GIVEN two tool windows, WHEN one closes twice, THEN the other keeps ownership until it closes."""
    editor = monitored_editor
    first, second = tk.Toplevel(root), tk.Toplevel(root)
    try:
        editor._retain_fc_operation_until_closed(first)
        editor._retain_fc_operation_until_closed(second)
        first.destroy()
        first.destroy()
        assert editor._connection_recovery.operation_active
    finally:
        if first.winfo_exists():
            first.destroy()
        second.destroy()
    assert not editor._connection_recovery.operation_active


def test_parameter_tool_bind_failure_does_not_leak_receive_ownership(monitored_editor: ParameterEditorWindow) -> None:
    """GIVEN a tool that cannot bind cleanup, WHEN ownership setup fails, THEN the lease is released."""
    root = MagicMock(spec=tk.Toplevel)
    root.bind.side_effect = tk.TclError("window destroyed")
    with pytest.raises(tk.TclError, match="window destroyed"):
        monitored_editor._retain_fc_operation_until_closed(root)
    assert not monitored_editor._connection_recovery.operation_active


def test_reconnection_retries_off_gui_thread_and_preserves_local_edits(monitored_editor: ParameterEditorWindow) -> None:
    """GIVEN an outage, WHEN retries eventually succeed, THEN the plugin resumes and pending widget edits are committed."""
    editor = monitored_editor
    plugin = MagicMock(spec=["on_suspend", "on_resume"])
    editor.current_plugin_view = plugin
    monitor = editor._connection_recovery._monitor
    monitor.poll.return_value = False
    attempts = iter(["Unavailable", "Different hardware ID", ""])
    worker_threads: list[int] = []

    def reconnect() -> str:
        worker_threads.append(threading.get_ident())
        return next(attempts)

    monitor.reconnect.side_effect = reconnect
    editor._connection_recovery.check()
    for _attempt in range(3):
        assert editor.navigation_lock.locked
        assert editor._connection_recovery._worker is not None
        editor._connection_recovery._worker.join(timeout=1)
        assert not editor._connection_recovery._worker.is_alive()
        editor._connection_recovery.check()

    assert len(worker_threads) == 3
    assert all(thread != threading.get_ident() for thread in worker_threads)
    assert not editor.navigation_lock.locked
    plugin.on_suspend.assert_called_once()
    plugin.on_resume.assert_called_once()
    editor.parameter_editor_table.view_port.focus_get().event_generate.assert_called_once_with("<FocusOut>", when="now")
    editor.parameter_editor.handle_write_changes_workflow.assert_not_called()
    editor.parameter_editor_table.repopulate_table.assert_called_once()


def test_editor_shutdown_retains_ownership_until_worker_finishes(monitored_editor: ParameterEditorWindow) -> None:
    """GIVEN a running reconnect, WHEN the editor closes, THEN the connection cannot leak into the next sub-application."""
    editor = monitored_editor
    monitor = editor._connection_recovery._monitor
    worker = MagicMock()
    editor._connection_recovery._worker = worker
    editor._connection_recovery._unlock = editor._lock_connection_plugin(editor._connection_recovery)
    assert not editor._stop_connection_monitor()
    assert monitor.cancelled.is_set()
    worker.join.assert_not_called()
    monitor.close.assert_not_called()
    assert editor.navigation_lock.locked

    worker.is_alive.return_value = False
    assert editor._stop_connection_monitor()
    monitor.close.assert_called_once()
    assert editor._connection_recovery is None
    assert not editor.navigation_lock.locked


def test_closing_during_recovery_keeps_tk_responsive_until_worker_yields(monitored_editor: ParameterEditorWindow) -> None:
    """
    Close safely while a slow telemetry recovery still owns the connection.

    GIVEN: A recovery worker is waiting for a parameter download
    WHEN: The user closes the editor and the worker later finishes
    THEN: Tk schedules another close attempt without joining and quits only after ownership is released
    """
    editor = monitored_editor
    worker = MagicMock()
    editor._connection_recovery._worker = worker
    with (
        patch.object(editor, "_commit_focused_edit_and_offer_save") as save,
        patch.object(editor, "_show_connection_status") as status,
    ):
        editor.close_connection_and_quit()
        worker.join.assert_not_called()
        editor.root.after.assert_called_once_with(50, editor._finish_pending_close)
        status.assert_called_once_with("Closing… Waiting for flight-controller recovery to stop.")
        editor.root.quit.assert_not_called()
        save.assert_not_called()

        worker.is_alive.return_value = False
        editor.root.after.call_args.args[1]()
        save.assert_called_once()
        editor.root.quit.assert_called_once()
        assert editor._connection_recovery is None


def test_recovery_locks_plugin_buttons_until_the_connection_owner_releases_them(
    monitored_editor: ParameterEditorWindow, root: tk.Tk
) -> None:
    """GIVEN a paused plugin with clickable controls, WHEN recovery owns reception, THEN the user cannot send commands."""
    editor = monitored_editor
    plugin = ttk.Frame(root)
    button = ttk.Button(plugin, text="Start calibration")
    disabled_button = ttk.Button(plugin, text="Unavailable", state="disabled")
    editor.current_plugin_view = cast("PluginView", plugin)
    try:
        unlock = editor._lock_connection_plugin(editor._connection_recovery._monitor)
        assert button.instate(("disabled",))
        unlock()
        assert not button.instate(("disabled",))
        assert disabled_button.instate(("disabled",))
        editor.navigation_lock.acquire(object())
        assert not button.instate(("disabled",))
    finally:
        plugin.destroy()


@pytest.mark.parametrize("visible", [False, True])
def test_report_visibility_does_not_prevent_idle_connection_monitoring(
    monitored_editor: ParameterEditorWindow, visible: bool
) -> None:
    """GIVEN a report without FC access, WHEN monitoring, THEN visibility does not imply receive ownership."""
    editor = monitored_editor
    report = MagicMock(spec=tk.Toplevel)
    report.winfo_viewable.return_value = visible
    editor.root.winfo_children.return_value = [report]
    editor._connection_recovery.check()
    editor._connection_recovery._monitor.poll.assert_called_once_with(read=True)


def test_close_during_configured_upload_keeps_monitor_until_upload_finishes(
    parameter_editor_window: ParameterEditorWindow,
) -> None:
    """GIVEN an active configured upload, WHEN closing, THEN defer shutdown until the upload yields the connection."""
    editor = parameter_editor_window
    editor._configured_upload_active = True
    with (
        patch.object(editor, "_stop_connection_monitor", return_value=True) as stop_monitor,
        patch.object(editor, "_commit_focused_edit_and_offer_save") as save,
    ):
        editor.close_connection_and_quit()
        assert editor._close_after_configured_upload
        stop_monitor.assert_not_called()
        save.assert_not_called()
        editor.root.quit.assert_not_called()

        editor._configured_upload_active = False
        editor.close_connection_and_quit()
        stop_monitor.assert_called_once()
        save.assert_called_once()
        editor.root.quit.assert_called_once()


@pytest.mark.parametrize("error", [KeyError("__tk__messagebox"), tk.TclError("bad window path name")])
def test_closing_still_saves_when_tk_focus_has_no_python_widget(
    parameter_editor_window: ParameterEditorWindow, error: Exception
) -> None:
    """GIVEN a native or destroyed popup owns focus, WHEN closing, THEN saving and quitting still complete."""
    editor = parameter_editor_window
    editor.parameter_editor_table.view_port.focus_get.side_effect = error
    editor.close_connection_and_quit()
    editor.parameter_editor.handle_write_changes_workflow.assert_called_once()
    editor.root.quit.assert_called_once()


def test_recovery_waits_for_bitmask_edits_before_repainting(monitored_editor: ParameterEditorWindow) -> None:
    """
    Recovery preserves rows referenced by an open bitmask dialog without a grab.

    GIVEN: A bitmask editor is open while a reconnect worker succeeds
    WHEN: The connection timer checks completion before and after the dialog closes
    THEN: The table is repainted once, only after the dialog releases its rows
    """
    editor = monitored_editor
    recovery = editor._connection_recovery
    assert recovery is not None
    table = cast("MagicMock", editor.parameter_editor_table)
    worker = MagicMock()
    worker.is_alive.return_value = False
    recovery._worker = worker
    recovery._state = RecoveryState.RECOVERING
    recovery._unlock = editor._lock_connection_plugin(recovery)
    resume = MagicMock()
    recovery._resume = resume
    table.bitmask_editor_open = True

    for _ in range(2):
        recovery.check()
        assert recovery.state is RecoveryState.RECOVERING
        assert editor.navigation_lock.locked
        table.repopulate_table.assert_not_called()
        resume.assert_not_called()

    table.bitmask_editor_open = False
    recovery.check()

    assert recovery.state is RecoveryState.MONITORING
    assert not editor.navigation_lock.locked
    table.repopulate_table.assert_called_once()
    resume.assert_called_once()


def test_recovery_resumes_plugin_when_tk_focus_points_to_a_destroyed_popup(monitored_editor: ParameterEditorWindow) -> None:
    """GIVEN stale focus after recovery, WHEN completion renders, THEN the plugin resumes and navigation unlocks."""
    editor = monitored_editor
    editor._connection_recovery._worker = MagicMock()
    editor._connection_recovery._worker.is_alive.return_value = False
    editor._connection_recovery._state = RecoveryState.RECOVERING
    resume_plugin = MagicMock()
    editor._connection_recovery._resume = resume_plugin
    editor._connection_recovery._unlock = editor._lock_connection_plugin(editor._connection_recovery)
    editor.parameter_editor_table.view_port.focus_get.side_effect = KeyError("missing-popup")
    editor._connection_recovery.check()
    resume_plugin.assert_called_once()
    assert not editor.navigation_lock.locked
    editor.parameter_editor_table.repopulate_table.assert_called_once()


@pytest.mark.parametrize("new_value", [1.0, 2.0, 3.0])
@pytest.mark.parametrize("refreshed_value", [2.0, None])
def test_recovery_refreshes_fc_cells_without_advancing_or_overwriting_edits(
    monitored_editor: ParameterEditorWindow, root: tk.Tk, new_value: float, refreshed_value: float | None
) -> None:
    """GIVEN edited parameters, WHEN recovery downloads new FC values, THEN repaint preserves the step and local edits."""
    editor = monitored_editor
    parameter = ArduPilotParameter("TEST_GAIN", Par(new_value, "Keep this reason"), fc_value=1.0)
    parameters = {parameter.name: parameter}
    editor.parameter_editor.current_step_parameters = parameters
    editor.parameter_editor.flight_controller.fc_parameters = (
        {parameter.name: refreshed_value} if refreshed_value is not None else {"OTHER_GAIN": 4.0}
    )
    editor.show_only_differences.get.return_value = True
    table = ParameterEditorTable(root, editor.parameter_editor, editor, parameters=parameters)
    editor.parameter_editor_table = table
    editor._connection_recovery._worker = MagicMock()
    editor._connection_recovery._worker.is_alive.return_value = False
    editor._connection_recovery._state = RecoveryState.RECOVERING
    with patch.object(editor, "on_skip_click") as skip:
        try:
            editor._connection_recovery.check()
            assert parameter.has_fc_value is (refreshed_value is not None)
            assert parameter.fc_value_as_string == ("2" if refreshed_value is not None else "N/A")
            assert parameter.value_as_string == str(int(new_value))
            assert parameter.change_reason == "Keep this reason"
            assert table.options.skip_when_no_differences
            skip.assert_not_called()
            if new_value != refreshed_value:
                expected_text = "2" if refreshed_value is not None else "N/A"
                assert str(table.view_port.grid_slaves(row=1, column=2)[0].cget("text")) == expected_text
        finally:
            table.destroy()


def test_recovery_reports_a_changed_rangefinder_port_once(parameter_editor_window: ParameterEditorWindow) -> None:
    """
    Recheck the firmware port order after recovery.

    GIVEN: The step selects SERIAL5 and the controller reports SERIAL2 as disabled
    WHEN: Reconnection reveals that SERIAL2 now uses the rangefinder protocol
    THEN: The user learns which port the firmware will use even though no missing row returned
    """
    window = parameter_editor_window
    model, controller, filesystem = _install_real_step_model(
        window, {"SERIAL5_PROTOCOL": 9.0}, {"SERIAL5_PROTOCOL": 9.0, "SERIAL2_PROTOCOL": -1.0}
    )
    filesystem.get_component.return_value = "Rangefinder"
    model._config_step_processor.variables["vehicle_components"] = {
        "Rangefinder": {"FC Connection": {"Type": "SERIAL5", "Protocol": "LightWareSerial"}}
    }
    window._connection_status = MagicMock()
    assert not model.new_final_row_infos()
    controller.fc_parameters["SERIAL2_PROTOCOL"] = 9.0

    window._finish_connection_recovery()
    window._finish_connection_recovery()

    show_info = cast("MagicMock", window.ui.show_info)
    show_info.assert_called_once()
    assert "SERIAL2" in show_info.call_args.args[1]


def test_recovery_restores_previously_absent_parameter_to_table_and_upload(
    monitored_editor: ParameterEditorWindow, root: tk.Tk
) -> None:
    """A recovered FC value brings a parameter removed as absent back into the step, table and upload."""
    editor = monitored_editor
    model, flight_controller, _filesystem = _install_real_step_model(editor, {"KNOWN": 1.0, "TEST_GAIN": 3.0}, {"KNOWN": 1.0})
    model.rebuild_current_step_parameters({"TEST_GAIN"})
    assert "TEST_GAIN" not in model.current_step_parameters
    flight_controller.fc_parameters["TEST_GAIN"] = 0.0
    table = ParameterEditorTable(root, model, editor)
    editor.parameter_editor_table = table
    try:
        editor._finish_connection_recovery()
        assert "TEST_GAIN" in model.current_step_parameters
        assert "TEST_GAIN" in table._new_value_widgets
        assert "TEST_GAIN" in table.get_upload_selected_params("simple")
    finally:
        table.destroy()


@pytest.mark.parametrize("platform", ["linux", "darwin"])
def test_user_can_close_bitmask_editor_after_recovery_repaints_rows(
    monitored_editor: ParameterEditorWindow, root: tk.Tk, platform: str
) -> None:
    """
    Checkbox edits remain usable after a recovery repaint.

    GIVEN a bitmask dialog opened during recovery with unsaved checkbox edits
    WHEN recovery repaints the table before the user closes the dialog
    THEN the dialog closes and its saved value appears in the replacement row.
    """
    editor = monitored_editor
    parameter = ArduPilotParameter(
        "TEST_OPTIONS", Par(1, "Keep this reason"), metadata={"Bitmask": {0: "First", 1: "Second"}}, fc_value=1
    )
    parameters = {parameter.name: parameter}
    editor.parameter_editor.current_step_parameters = parameters
    editor.parameter_editor.flight_controller.fc_parameters = {parameter.name: 3}
    editor.parameter_editor.update_parameter_object.side_effect = ParameterEditor.update_parameter_object
    with patch(
        "ardupilot_methodic_configurator.frontend_tkinter_parameter_editor_table.UsagePopupWindow.should_display",
        return_value=False,
    ):
        table = ParameterEditorTable(root, editor.parameter_editor, editor, parameters=parameters)
        editor.parameter_editor_table = table
        table.repopulate_table(show_only_differences=False, gui_complexity=editor.gui_complexity)
        entry = table._new_value_widgets[parameter.name]
        difference_label = table._value_is_different_labels[parameter.name]
        reason_entry = cast("ttk.Entry", table.view_port.grid_slaves(row=1, column=7)[0])
        event = tk.Event()
        event.widget = entry

        def recover_and_close(window: tk.Toplevel) -> None:
            checkbox = cast("ttk.Checkbutton", window.winfo_children()[0].winfo_children()[1])
            checkbox.invoke()
            # Exercise stale-row cleanup directly: real recovery defers while this dialog is open.
            editor._finish_connection_recovery()
            assert not entry.winfo_exists()
            assert not reason_entry.winfo_exists()
            window.tk.call(window.protocol("WM_DELETE_WINDOW"))
            assert not window.winfo_exists()

        try:
            with (
                patch("ardupilot_methodic_configurator.frontend_tkinter_parameter_editor_table.sys_platform", platform),
                patch.object(table, "_center_and_focus_window"),
                patch.object(tk.Misc, "update_idletasks"),
                patch.object(tk.Misc, "wait_window", autospec=True, side_effect=recover_and_close),
            ):
                table._open_bitmask_selection_window(event, parameter, reason_entry, difference_label)
            assert parameter.value_as_string == "3"
            assert parameter.change_reason == "Keep this reason"
            assert table._new_value_widgets[parameter.name].get() == "3"
            assert table._value_is_different_labels[parameter.name].cget("text") == " "
        finally:
            table.destroy()


def test_recovery_retries_plugin_enabled_by_component_edit(monitored_editor: ParameterEditorWindow, root: tk.Tk) -> None:
    """
    Recovery replaces a connection placeholder with the newly enabled plugin.

    GIVEN a component edit enables a plugin while recovery has no FC parameter cache
    WHEN the connection recovers and its parameter cache is available again
    THEN the placeholder is replaced by the plugin without navigating to another step.
    """
    editor = monitored_editor
    plugin = {"name": "esc_rpm_scale", "placement": "left"}
    editor.inline_component_editor = MagicMock()
    editor.inline_component_editor.get_component_data.return_value = {"Components": {"ESC": {}}}
    editor.parameter_editor.get_plugin.return_value = plugin
    editor.parameter_editor.create_plugin_data_model.return_value = None
    editor.parameter_editor.current_step_parameters = {}
    editor.parameter_editor.flight_controller.fc_parameters = {}
    editor.main_frame = ttk.Frame(root)
    editor.parameter_area_container = ttk.Frame(editor.main_frame)
    plugin_view = MagicMock()
    try:
        with (
            patch.object(parameter_editor_module.plugin_factory, "is_registered", return_value=True),
            patch.object(parameter_editor_module.plugin_factory, "create", return_value=plugin_view),
        ):
            editor._on_component_data_changed()
            parent = editor.parameter_area_paned.nametowidget(editor.parameter_area_paned.panes()[0])
            placeholder = parent.winfo_children()[0]
            assert editor.current_plugin == plugin
            assert editor.current_plugin_view is None
            editor.parameter_editor.create_plugin_data_model.return_value = object()
            editor.parameter_editor.flight_controller.fc_parameters = {"TEST_OPTIONS": 3}
            editor._connection_recovery._state = RecoveryState.RECOVERING
            editor._connection_recovery._worker = MagicMock()
            editor._connection_recovery._worker.is_alive.return_value = False
            editor._connection_recovery.check()

        assert not placeholder.winfo_exists()
        assert editor.current_plugin_view is plugin_view
        plugin_view.on_activate.assert_called_once()
    finally:
        editor.main_frame.destroy()


@pytest.mark.parametrize("owner_gone", ["plugin", "window"])
def test_recovery_does_not_resume_a_replaced_plugin(monitored_editor: ParameterEditorWindow, owner_gone: str) -> None:
    """GIVEN a paused plugin, WHEN its owner is replaced or destroyed before recovery finishes, THEN it stays stopped."""
    editor = monitored_editor
    plugin = MagicMock()
    editor.current_plugin_view = plugin
    resume = editor._pause_connection_plugin()
    assert resume is not None
    if owner_gone == "plugin":
        editor.current_plugin_view = MagicMock()
    else:
        editor.root.winfo_exists.return_value = False
    resume()
    plugin.on_resume.assert_not_called()


def test_close_during_recovery_keeps_tk_responsive_until_worker_yields(monitored_editor: ParameterEditorWindow) -> None:
    """GIVEN a blocked connection attempt, WHEN closing, THEN Tk schedules completion and keeps the FC locked meanwhile."""
    editor = monitored_editor
    worker = MagicMock()
    editor._connection_recovery._worker = worker
    editor._connection_recovery._unlock = editor._lock_connection_plugin(editor._connection_recovery)
    editor.close_connection_and_quit()
    editor.close_connection_and_quit()
    editor.close_connection_and_quit()
    editor.root.after.assert_called_once_with(50, editor._finish_pending_close)
    worker.join.assert_not_called()
    assert editor.navigation_lock.locked
    editor.root.quit.assert_not_called()
    worker.is_alive.return_value = False
    retry = editor.root.after.call_args.args[1]
    retry()
    editor.close_connection_and_quit()
    assert not editor.navigation_lock.locked
    editor.root.quit.assert_called_once()
    editor.parameter_editor.handle_write_changes_workflow.assert_called_once()


def test_close_tears_down_plugin_before_quitting(monitored_editor: ParameterEditorWindow) -> None:
    """The plugin can cancel its operation while the controller is still connected."""
    editor = monitored_editor
    plugin = MagicMock()
    editor.current_plugin_view = plugin
    order = MagicMock()
    order.attach_mock(plugin.destroy, "destroy")
    order.attach_mock(editor.root.quit, "quit")
    editor.close_connection_and_quit()
    assert [call[0] for call in order.mock_calls] == ["destroy", "quit"]


def test_inspector_disables_plugin_controls_without_a_modal_grab(monitored_editor: ParameterEditorWindow, root: tk.Tk) -> None:
    """GIVEN macOS permits input outside the inspector, WHEN it opens, THEN plugin controls stay disabled until it closes."""
    editor = monitored_editor
    plugin = ttk.Frame(root)
    button = ttk.Button(plugin, text="Start motor")
    editor.current_plugin_view = cast("PluginView", plugin)

    def wait(_window: object) -> None:
        assert button.instate(("disabled",))
        assert editor.navigation_lock.locked

    editor.root.wait_window.side_effect = wait
    with patch.object(parameter_editor_module, "open_mavlink_inspector_window"):
        try:
            editor.on_mavlink_inspector_click()
            assert not button.instate(("disabled",))
            assert not editor.navigation_lock.locked
        finally:
            plugin.destroy()
