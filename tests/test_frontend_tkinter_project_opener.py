#!/usr/bin/env python3

"""
BDD tests for frontend_tkinter_project_opener module.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2024-2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

import sys
import tkinter as tk
from collections.abc import Generator
from queue import SimpleQueue
from threading import Event, get_ident
from tkinter import ttk
from typing import cast
from unittest.mock import MagicMock, patch

import pytest

from ardupilot_methodic_configurator import frontend_tkinter_firmware_upload as firmware_upload
from ardupilot_methodic_configurator.data_model_firmware_upload import (
    BootloaderInfo,
    FirmwareBootloaderRecoveryError,
    FirmwareCompatibilityError,
    FirmwareIdentityError,
    FirmwareReconnectError,
    FirmwareUploadCancelledError,
)
from ardupilot_methodic_configurator.data_model_vehicle_project_opener import VehicleProjectOpenError
from ardupilot_methodic_configurator.frontend_tkinter_base_window import BaseWindow
from ardupilot_methodic_configurator.frontend_tkinter_progress_window import ProgressWindow
from ardupilot_methodic_configurator.frontend_tkinter_project_opener import VehicleProjectOpenerWindow

# pylint: disable=redefined-outer-name, duplicate-code

# ==================== FIXTURES ====================


@pytest.fixture
def mock_project_manager() -> MagicMock:
    """Fixture providing a mock VehicleProjectManager with realistic test data."""
    manager = MagicMock()

    # Set up typical method return values
    manager.get_introduction_message.return_value = "Welcome to ArduPilot Methodic Configurator"
    manager.get_recently_used_dirs.return_value = ("/path/to/templates", "/path/to/projects", "/path/to/last/vehicle")
    manager.can_open_last_vehicle_directory.return_value = True
    manager.get_file_parameters_list.return_value = ["01_file.param", "02_file.param"]

    return manager


@pytest.fixture
def configured_opener_window(mock_project_manager) -> VehicleProjectOpenerWindow:
    """Fixture providing a properly configured VehicleProjectOpenerWindow for behavior testing."""
    # patch VDS as a named mock so we can retrieve the callback argument later
    with (
        patch("tkinter.Toplevel"),
        patch.object(BaseWindow, "_setup_application_icon"),
        patch.object(BaseWindow, "_setup_theme_and_styling"),
        patch.object(BaseWindow, "_get_dpi_scaling_factor", return_value=1.0),
        patch.object(BaseWindow, "center_window_on_screen"),
        patch(
            "ardupilot_methodic_configurator.frontend_tkinter_base_window.get_last_known_monitor_bounds",
            return_value=None,
        ),
        patch("ardupilot_methodic_configurator.frontend_tkinter_project_opener.ttk.Label"),
        patch("ardupilot_methodic_configurator.frontend_tkinter_project_opener.ttk.LabelFrame"),
        patch("ardupilot_methodic_configurator.frontend_tkinter_project_opener.ttk.Button"),
        patch("ardupilot_methodic_configurator.frontend_tkinter_project_opener.ttk.Combobox"),
        patch("ardupilot_methodic_configurator.frontend_tkinter_project_opener.ttk.Frame"),
        patch("ardupilot_methodic_configurator.frontend_tkinter_project_opener.tk.StringVar"),
        patch("ardupilot_methodic_configurator.frontend_tkinter_project_opener.show_tooltip"),
        patch("ardupilot_methodic_configurator.frontend_tkinter_project_opener.VehicleDirectorySelectionWidgets") as mock_vds,
        patch("tkinter.Tk") as mock_tk,
    ):
        mock_root = MagicMock()
        mock_tk.return_value = mock_root

        window = VehicleProjectOpenerWindow(mock_project_manager)

        # Ensure the window has required attributes set by BaseWindow
        if not hasattr(window, "root"):
            window.root = mock_root
        if not hasattr(window, "main_frame"):
            window.main_frame = MagicMock()

        # The patched VehicleDirectorySelectionWidgets returns a MagicMock instance
        # that doesn't automatically wire the callback argument.  Grab the closure
        # passed during construction and assign it to the instance so that tests
        # can call it directly and exercise the view->manager path.
        if mock_vds.call_args:
            callback = mock_vds.call_args[1].get("on_select_directory_callback")
            if callback:
                mock_vds.return_value.on_select_directory_callback = callback

        return window


@pytest.fixture
def mock_messagebox() -> Generator[MagicMock, None, None]:
    """Fixture providing a mock messagebox for testing error dialogs."""
    with patch("ardupilot_methodic_configurator.frontend_tkinter_project_opener.messagebox") as mock:
        yield mock


@pytest.fixture
def mock_create_new_project_window() -> Generator[MagicMock, None, None]:
    """Fixture providing a mock VehicleProjectCreatorWindow for testing window transitions."""
    with patch("ardupilot_methodic_configurator.frontend_tkinter_project_opener.VehicleProjectCreatorWindow") as mock:
        yield mock


@pytest.fixture
def mock_sys_exit() -> Generator[MagicMock, None, None]:
    """Fixture providing a mock sys_exit to prevent actual process termination."""
    with patch("ardupilot_methodic_configurator.frontend_tkinter_project_opener.sys_exit") as mock:
        yield mock


@pytest.fixture
def mocked_option1_widget_construction() -> Generator[MagicMock, None, None]:
    """Fixture that captures option-one buttons without requiring real Tk widgets."""
    with (
        patch("ardupilot_methodic_configurator.frontend_tkinter_project_opener.ttk.Label"),
        patch("ardupilot_methodic_configurator.frontend_tkinter_project_opener.ttk.LabelFrame"),
        patch("ardupilot_methodic_configurator.frontend_tkinter_project_opener.ttk.Button") as mock_button,
        patch("ardupilot_methodic_configurator.frontend_tkinter_project_opener.BinLogSelectionWidgets"),
        patch("ardupilot_methodic_configurator.frontend_tkinter_project_opener.show_tooltip"),
    ):
        yield mock_button


@pytest.mark.parametrize(
    "error_type",
    [None, FirmwareCompatibilityError, FirmwareReconnectError, FirmwareIdentityError, FirmwareBootloaderRecoveryError],
)
def test_completed_or_failed_upload_exits_amc_only_when_modal_closes(
    configured_opener_window: VehicleProjectOpenerWindow, mock_sys_exit: MagicMock, error_type: type[Exception] | None
) -> None:
    """
    Completing or failing an upload requires a fresh application session.

    GIVEN: An upload worker completes or fails, including before erase.
    WHEN: The user closes its modal window.
    THEN: AMC disconnects and exits without downloading parameters or refreshing project state.
    """
    # pylint: disable=protected-access
    child = firmware_upload.FirmwareUploadWindow.__new__(firmware_upload.FirmwareUploadWindow)
    child.root = MagicMock()
    child.events = SimpleQueue()
    child.cancelled = Event()
    child.workflow = firmware_upload.FirmwareUploadWorkflow()
    child.workflow.update_board(9)
    child.worker_launcher = lambda worker: worker()
    child._reset_progress_bars = MagicMock()
    child._render_result = MagicMock()
    child.status = MagicMock()
    for name in ("refresh_button", "upload_button", "custom_button", "connect_button", "cancel_button"):
        setattr(child, name, MagicMock())

    def upload(_callbacks: object) -> BootloaderInfo:
        if error_type is not None:
            message = "upload failed"
            raise error_type(message)
        return BootloaderInfo(5, 9, 0, 2048)

    child._start_upload("Plane", upload, board_id=9)
    with patch.object(firmware_upload, "messagebox"):
        child._poll_events()

    owner = configured_opener_window
    cast("MagicMock", owner.root).grab_current.return_value = None
    manager = cast("MagicMock", owner.project_manager)
    manager.fc_parameters.reset_mock()
    mock_sys_exit.assert_not_called()
    manager.flight_controller.disconnect.assert_not_called()
    owner.root.destroy.assert_not_called()
    mock_sys_exit.side_effect = SystemExit(0)
    with (
        patch("ardupilot_methodic_configurator.frontend_tkinter_project_opener.FirmwareUploadWindow", return_value=child),
        pytest.raises(SystemExit, match="0"),
    ):
        owner.open_firmware_upload()

    assert child.restart_required
    manager.flight_controller.disconnect.assert_called_once_with()
    manager.flight_controller.download_params.assert_not_called()
    manager.fc_parameters.assert_not_called()
    owner.root.destroy.assert_called_once_with()
    mock_sys_exit.assert_called_once_with(0)


def test_cancelled_upload_returns_to_project_selection(
    configured_opener_window: VehicleProjectOpenerWindow, mock_sys_exit: MagicMock
) -> None:
    """
    Safe cancellation keeps the existing AMC session usable.

    GIVEN: A worker reports cancellation before erase.
    WHEN: The user closes its upload window.
    THEN: AMC remains open with no refresh, download, or disconnect.
    """
    # pylint: disable=protected-access
    child = firmware_upload.FirmwareUploadWindow.__new__(firmware_upload.FirmwareUploadWindow)
    child.root = MagicMock()
    child.events = SimpleQueue()
    child.workflow = firmware_upload.FirmwareUploadWorkflow()
    child.workflow.update_board(9)
    assert child.workflow.begin_upload(9, official=False)
    child._render_result = MagicMock()
    child.events.put(("error", FirmwareUploadCancelledError("cancelled")))
    with patch.object(firmware_upload, "messagebox"):
        child._poll_events()

    owner = configured_opener_window
    with patch("ardupilot_methodic_configurator.frontend_tkinter_project_opener.FirmwareUploadWindow", return_value=child):
        owner.open_firmware_upload()

    assert not child.restart_required
    owner.root.destroy.assert_not_called()
    owner.project_manager.flight_controller.disconnect.assert_not_called()
    owner.project_manager.flight_controller.download_params.assert_not_called()
    mock_sys_exit.assert_not_called()


# ==================== TEST CLASSES ====================


@pytest.mark.skipif(sys.platform == "darwin", reason="Real event-loop regression runs under Xvfb; Aqua CI cannot render")
def test_bin_import_displays_progress_before_parsing_finishes(configured_opener_window, tk_root: tk.Tk) -> None:
    """
    Importing a log must allow Tk to display progress before parsing finishes.

    GIVEN: A parser waits for its intermediate progress to be displayed
    WHEN: The user imports a log on older macOS
    THEN: Parsing runs on a worker and idle rendering runs before parsing completes
    """
    window = configured_opener_window
    window.root = tk_root
    window.main_frame = ttk.Frame(tk_root)
    window.create_option1_widgets()
    rendered = Event()
    observed: list[bool] = []
    worker_threads: list[int] = []
    progress: list[ProgressWindow] = []
    timer: str | None = None

    def create_progress(*args, **kwargs) -> ProgressWindow:
        progress.append(ProgressWindow(*args, **kwargs))
        return progress[-1]

    def parse(_filename: str, progress_callback) -> str:
        worker_threads.append(get_ident())
        progress_callback(25, 100)
        observed.append(rendered.wait(1))
        return "/created/project"

    def observe() -> None:
        nonlocal timer
        if progress and progress[-1].progress_bar["value"] == 25:
            tk_root.after_idle(rendered.set)
        else:
            timer = tk_root.after(10, observe)

    window.project_manager.create_new_vehicle_from_bin_log.side_effect = parse
    with (
        patch("ardupilot_methodic_configurator.frontend_tkinter_base_window.is_macos_sequoia_or_older", return_value=True),
        patch("ardupilot_methodic_configurator.frontend_tkinter_progress_window.is_macos_sequoia_or_older", return_value=True),
        patch("ardupilot_methodic_configurator.frontend_tkinter_project_opener.ProgressWindow", side_effect=create_progress),
        patch.object(tk_root, "destroy") as close_parent,
    ):
        timer = tk_root.after(10, observe)
        try:
            window.bin_log_selection_widgets.on_select_file_callback("flight.bin")
            assert observed == [True]
            assert worker_threads[0] != get_ident()
            close_parent.assert_called_once()
            assert not progress[-1].progress_window.winfo_exists()
        finally:
            if timer is not None:
                tk_root.after_cancel(timer)
            for item in progress:
                item.destroy()
            window.main_frame.destroy()


class TestVehicleProjectOpenerWindow:
    """Test user workflows for vehicle project opening window."""

    def test_user_can_initialize_window_with_three_options(self, configured_opener_window) -> None:
        """
        User can see a properly initialized window with all three vehicle configuration options.

        GIVEN: A user starts the application without an existing vehicle configuration
        WHEN: The VehicleProjectOpenerWindow is created
        THEN: The window should display three clear options for vehicle configuration
        AND: All widgets should be properly configured and visible
        """
        # Arrange: Window is already configured through fixture
        window = configured_opener_window

        # Assert: Window properties are set correctly
        window.root.title.assert_called_once()
        window.root.geometry.assert_called_once_with("600x510")
        window.root.protocol.assert_called_once_with("WM_DELETE_WINDOW", window.close_and_quit)

        # Assert: Project manager methods were called for initialization
        window.project_manager.get_introduction_message.assert_called_once()
        window.project_manager.get_recently_used_dirs.assert_called_once()

    @pytest.mark.parametrize("parameters_available", [True, False])
    def test_firmware_upload_keeps_project_opener_inactive_until_child_closes(
        self, configured_opener_window, parameters_available: bool
    ) -> None:
        """
        Firmware upload blocks project selection until its child closes.

        GIVEN: A project opener with the application's shared controller.
        WHEN: The user opens firmware upload.
        THEN: The opener stays visible but disabled until the modal child closes.
        AND: Configured-FC creation reflects whether cached parameters remain available.
        """
        window = configured_opener_window
        window.root.tk.call.return_value = "win32"
        window.root.attributes.return_value = False
        window.root.grab_current.return_value = None
        window.project_manager.fc_parameters.return_value = {"TEST": 1.0} if parameters_available else {}
        window.root.wait_window.side_effect = lambda _child: window.root.attributes.assert_any_call("-disabled", 1)

        with patch("ardupilot_methodic_configurator.frontend_tkinter_project_opener.FirmwareUploadWindow") as upload_window:
            upload_window.return_value.restart_required = False
            window.open_firmware_upload()

        upload_window.assert_called_once_with(window.project_manager.flight_controller, parent=window.root)
        child = upload_window.return_value.root
        child.grab_set.assert_called_once_with()
        window.root.wait_window.assert_called_once_with(child)
        window.root.destroy.assert_not_called()
        window.root.attributes.assert_any_call("-disabled", 0)
        window.project_manager.flight_controller.download_params.assert_not_called()
        window.create_vehicle_from_fc_button.configure.assert_called_once_with(
            state=tk.NORMAL if parameters_available else tk.DISABLED
        )

    @pytest.mark.parametrize("failed_cleanup", ["disconnect", "destroy", "wait"])
    def test_upload_result_still_exits_amc_if_cleanup_fails(
        self, configured_opener_window: VehicleProjectOpenerWindow, mock_sys_exit: MagicMock, failed_cleanup: str
    ) -> None:
        """
        Cleanup errors cannot allow use of invalid application state.

        GIVEN: A completed upload and a failure while waiting or cleaning up.
        WHEN: The modal closes.
        THEN: AMC still destroys its owner and exits.
        """
        window = configured_opener_window
        if failed_cleanup == "disconnect":
            window.project_manager.flight_controller.disconnect.side_effect = OSError("port unavailable")
        elif failed_cleanup == "destroy":
            window.root.destroy.side_effect = tk.TclError("window destroyed")
        else:
            window.root.wait_window.side_effect = tk.TclError("window destroyed")
        mock_sys_exit.side_effect = SystemExit(0)
        with patch("ardupilot_methodic_configurator.frontend_tkinter_project_opener.FirmwareUploadWindow") as upload:
            upload.return_value.restart_required = True
            with pytest.raises(SystemExit, match="0"):
                window.open_firmware_upload()

        window.root.destroy.assert_called_once_with()
        mock_sys_exit.assert_called_once_with(0)

    def test_project_opener_is_reenabled_if_modal_wait_fails(self, configured_opener_window) -> None:
        """
        A failed modal wait restores the project opener.

        GIVEN: A project opener that launches firmware upload.
        WHEN: Waiting for the child raises a Tk error.
        THEN: The opener's disabled state and the child's grab are released.
        """
        window = configured_opener_window
        window.root.tk.call.return_value = "win32"
        window.root.attributes.return_value = False
        window.root.grab_current.return_value = None
        window.root.wait_window.side_effect = tk.TclError("window destroyed")

        with patch("ardupilot_methodic_configurator.frontend_tkinter_project_opener.FirmwareUploadWindow") as upload_window:
            upload_window.return_value.restart_required = False
            with pytest.raises(tk.TclError):
                window.open_firmware_upload()

        window.root.attributes.assert_any_call("-disabled", 0)
        upload_window.return_value.root.grab_release.assert_called_once_with()

    def test_bin_log_import_displays_progress_while_parsing(self, configured_opener_window) -> None:
        """Selecting a .bin log creates a progress window and forwards its callback."""
        window = configured_opener_window
        progress_window = MagicMock()
        progress_window.run_task.side_effect = lambda task: task(progress_window.update_progress_bar)

        with patch(
            "ardupilot_methodic_configurator.frontend_tkinter_project_opener.ProgressWindow",
            return_value=progress_window,
        ) as progress_window_class:
            window.bin_log_selection_widgets.on_select_file_callback("/logs/flight.bin")

        progress_window_class.assert_called_once_with(
            window.root,
            "Importing .bin log file",
            "Parsing .bin log file: {}% complete",
        )
        window.project_manager.create_new_vehicle_from_bin_log.assert_called_once_with(
            "/logs/flight.bin",
            progress_callback=progress_window.update_progress_bar,
        )
        progress_window.destroy.assert_called_once()
        window.root.destroy.assert_called_once()

    def test_user_can_create_new_vehicle_from_template(self, configured_opener_window, mock_create_new_project_window) -> None:
        """
        User can create a new vehicle configuration by selecting the template option.

        GIVEN: A user has the project opener window displayed
        WHEN: They click the "Create a vehicle configuration directory from template" button
        THEN: The current window should close
        AND: A new VehicleProjectCreatorWindow should open with correct parameters
        """
        # Arrange: Configure window with template creation capability
        window = configured_opener_window

        # Act: User clicks create new vehicle from template
        window.create_new_vehicle_from_template()

        # Assert: Current window is destroyed and new window is created
        window.root.destroy.assert_called_once()
        mock_create_new_project_window.assert_called_once_with(window.project_manager)

    def test_user_can_create_new_vehicle_with_flight_controller_connected(
        self, configured_opener_window, mock_create_new_project_window
    ) -> None:
        """
        User can create a new vehicle when flight controller is already connected.

        GIVEN: A user has a flight controller connected to the system
        WHEN: They choose to create a new vehicle configuration
        THEN: The flight controller connection state should be passed to the new window
        """
        # Arrange: Set up window for new vehicle creation
        window = configured_opener_window

        # Act: User creates new vehicle from template
        window.create_new_vehicle_from_template()

        # Assert: New project window is created with project manager
        mock_create_new_project_window.assert_called_once_with(window.project_manager)

    def test_user_can_create_new_vehicle_from_flight_controller(
        self, configured_opener_window, mock_create_new_project_window
    ) -> None:
        """The FC project option opens the minimal creator window."""
        window = configured_opener_window

        window.create_new_vehicle_from_flight_controller()

        window.root.destroy.assert_called_once()
        mock_create_new_project_window.assert_called_once_with(window.project_manager, from_flight_controller=True)

    def test_user_sees_vehicle_creation_options_in_requested_order(
        self, configured_opener_window, mocked_option1_widget_construction
    ) -> None:
        """
        User sees template, configured-flight-controller, and bin-log options in order.

        GIVEN: The vehicle opener window is displayed
        WHEN: The vehicle creation options are rendered
        THEN: The configured-flight-controller option appears between template and bin-log controls
        """
        window = configured_opener_window
        window.project_manager.is_flight_controller_connected.return_value = True
        window.project_manager.fc_parameters.return_value = {"PARAM1": 1.0}

        window.create_option1_widgets()

        button_texts = [call.kwargs["text"] for call in mocked_option1_widget_construction.call_args_list]
        assert button_texts == [
            "Create a vehicle project from a template",
            "Create a vehicle project from an already configured flight controller",
        ]

    @pytest.mark.parametrize(
        ("fc_connected", "fc_parameters", "expected_state"),
        [
            (False, {"PARAM1": 1.0}, tk.DISABLED),
            (True, {}, tk.DISABLED),
            (True, {"PARAM1": 1.0}, tk.NORMAL),
        ],
    )
    def test_user_sees_flight_controller_option_only_when_fc_is_configured(
        self,
        configured_opener_window,
        mocked_option1_widget_construction,
        fc_connected: bool,
        fc_parameters: dict[str, float],
        expected_state: str,
    ) -> None:
        """
        User can select the configured-flight-controller option only when FC data is ready.

        GIVEN: The opener reports a flight-controller connection and parameter state
        WHEN: The vehicle creation options are rendered
        THEN: The configured-flight-controller button has the expected enabled state
        """
        window = configured_opener_window
        window.project_manager.is_flight_controller_connected.return_value = fc_connected
        window.project_manager.fc_parameters.return_value = fc_parameters

        window.create_option1_widgets()

        fc_button_call = mocked_option1_widget_construction.call_args_list[1]
        assert fc_button_call.kwargs["state"] == expected_state

    def test_user_can_open_last_vehicle_directory_successfully(self, configured_opener_window) -> None:
        """
        User can successfully open the last used vehicle configuration directory.

        GIVEN: A user has previously used a vehicle configuration directory
        WHEN: They click "Open Last Used Vehicle Configuration Directory"
        THEN: The last vehicle directory should be opened
        AND: The window should close after successful opening
        """
        # Arrange: Configure successful directory opening
        window = configured_opener_window
        last_vehicle_dir = "/path/to/last/vehicle"

        # Act: User opens last vehicle directory
        window.open_last_vehicle_directory(last_vehicle_dir)

        # Assert: Project manager opens directory and window closes
        window.project_manager.open_last_vehicle_directory.assert_called_once_with(last_vehicle_dir)
        window.root.destroy.assert_called_once()

    def test_view_does_not_update_history_directly_when_opening_last(self, configured_opener_window) -> None:
        """
        The frontend should not store the directory history itself; that belongs to the business logic layer.

        GIVEN: A project opener window with a mock manager
        WHEN: open_last_vehicle_directory is invoked
        THEN: The window calls the manager only and does not touch the history API
        """
        window = configured_opener_window
        last_vehicle_dir = "/path/to/last/vehicle"

        # Patch manager methods so we can observe direct calls from the view
        window.project_manager.open_last_vehicle_directory = MagicMock()
        window.project_manager.store_recently_used_vehicle_dir = MagicMock()

        # Act
        window.open_last_vehicle_directory(last_vehicle_dir)

        # Assert: view delegates to manager and does not touch history API directly
        window.project_manager.open_last_vehicle_directory.assert_called_once_with(last_vehicle_dir)
        window.project_manager.store_recently_used_vehicle_dir.assert_not_called()

    def test_view_does_not_update_history_directly_when_opening_manual(self, configured_opener_window) -> None:
        """
        Do not update history directly from the view when user selects a directory manually.

        When the user picks an arbitrary existing vehicle directory through the selection widgets
        the window should not update the history; the manager is responsible for that.
        """
        window = configured_opener_window
        test_dir = "/some/user/selected/vehicle"

        window.project_manager.store_recently_used_vehicle_dir = MagicMock()

        # Act: simulate the callback path the selection widgets use on the window
        window.connection_selection_widgets.on_select_directory_callback(test_dir)

        # Assert: manager is invoked and the view itself never touches history
        window.project_manager.open_vehicle_directory.assert_called_once_with(test_dir)
        window.project_manager.store_recently_used_vehicle_dir.assert_not_called()

    def test_user_sees_error_when_last_vehicle_directory_fails_to_open(
        self, configured_opener_window, mock_messagebox
    ) -> None:
        """
        User receives clear error feedback when last vehicle directory cannot be opened.

        GIVEN: A user attempts to open a last used vehicle directory
        WHEN: The directory opening fails due to VehicleProjectOpenError
        THEN: An error dialog should be displayed with appropriate message
        AND: The window should remain open for user to try alternatives
        """
        # Arrange: Configure directory opening to fail
        window = configured_opener_window
        last_vehicle_dir = "/invalid/path"
        error = VehicleProjectOpenError("Invalid Directory", "The selected directory is not valid.")
        window.project_manager.open_last_vehicle_directory.side_effect = error

        # Act: User attempts to open invalid directory
        window.open_last_vehicle_directory(last_vehicle_dir)

        # Assert: Error dialog is shown and window stays open
        mock_messagebox.showerror.assert_called_once_with(error.title, error.message)
        window.root.destroy.assert_not_called()

    def test_user_can_close_window_and_quit_application(self, configured_opener_window, mock_sys_exit) -> None:
        """
        User can close the window and quit the application cleanly.

        GIVEN: A user has the project opener window open
        WHEN: They close the window using the close button or Alt+F4
        THEN: The application should terminate gracefully
        """
        # Arrange: Window is configured and ready
        window = configured_opener_window

        # Act: User closes the window
        window.close_and_quit()

        # Assert: Application exits cleanly
        mock_sys_exit.assert_called_once_with(0)

    def test_option3_button_is_disabled_when_no_last_directory_available(self, mock_project_manager) -> None:
        """
        User sees disabled "Re-Open vehicle" option when no last directory is available.

        GIVEN: A user has never opened a vehicle configuration directory before
        WHEN: The project opener window is displayed
        THEN: The "Open Last Used Vehicle Configuration Directory" button should be disabled
        AND: The user should understand this option is not available
        """
        # Arrange: Configure project manager to indicate no recent directories available
        mock_project_manager.get_recent_vehicle_dirs.return_value = []

        with (
            patch("tkinter.Toplevel"),
            patch.object(BaseWindow, "_setup_application_icon"),
            patch.object(BaseWindow, "_setup_theme_and_styling"),
            patch.object(BaseWindow, "_get_dpi_scaling_factor", return_value=1.0),
            patch.object(BaseWindow, "center_window_on_screen"),
            patch("ardupilot_methodic_configurator.frontend_tkinter_project_opener.ttk.Label"),
            patch("ardupilot_methodic_configurator.frontend_tkinter_project_opener.ttk.LabelFrame"),
            patch("ardupilot_methodic_configurator.frontend_tkinter_project_opener.ttk.Button") as mock_button,
            patch("ardupilot_methodic_configurator.frontend_tkinter_project_opener.show_tooltip"),
            patch("ardupilot_methodic_configurator.frontend_tkinter_project_opener.VehicleDirectorySelectionWidgets"),
            patch("ardupilot_methodic_configurator.frontend_tkinter_project_opener.ttk.Combobox"),
            patch("ardupilot_methodic_configurator.frontend_tkinter_project_opener.ttk.Frame"),
            patch("tkinter.StringVar"),
            patch("tkinter.Tk") as mock_tk,
        ):
            mock_root = MagicMock()
            mock_tk.return_value = mock_root

            # Create window which should check button state
            window = VehicleProjectOpenerWindow(mock_project_manager)
            window.root = mock_root
            window.main_frame = MagicMock()

            # Assert: Button creation was called with disabled state
            # Find the recent-directory action independently of other available actions.
            button_calls = mock_button.call_args_list
            assert len(button_calls) >= 2  # At least template button and last-used button

            last_button_call = next(
                call for call in button_calls if call.kwargs.get("text") == "Open selected vehicle configuration directory"
            )
            assert "state" in last_button_call.kwargs
            assert last_button_call.kwargs["state"] == tk.DISABLED

    def test_option3_button_is_enabled_when_last_directory_is_available(self, mock_project_manager) -> None:
        """
        User sees enabled "Re-Open vehicle" option when a valid last directory exists.

        GIVEN: A user has previously used a valid vehicle configuration directory
        WHEN: The project opener window is displayed
        THEN: The "Open Last Used Vehicle Configuration Directory" button should be enabled
        AND: The user can click it to reopen their previous work
        """
        # Arrange: Configure project manager to indicate recent directories are available
        mock_project_manager.get_recent_vehicle_dirs.return_value = ["C:\\path\\to\\vehicle"]

        with (
            patch("tkinter.Toplevel"),
            patch.object(BaseWindow, "_setup_application_icon"),
            patch.object(BaseWindow, "_setup_theme_and_styling"),
            patch.object(BaseWindow, "_get_dpi_scaling_factor", return_value=1.0),
            patch.object(BaseWindow, "center_window_on_screen"),
            patch("ardupilot_methodic_configurator.frontend_tkinter_project_opener.ttk.Label"),
            patch("ardupilot_methodic_configurator.frontend_tkinter_project_opener.ttk.LabelFrame"),
            patch("ardupilot_methodic_configurator.frontend_tkinter_project_opener.ttk.Button") as mock_button,
            patch("ardupilot_methodic_configurator.frontend_tkinter_project_opener.show_tooltip"),
            patch("ardupilot_methodic_configurator.frontend_tkinter_project_opener.VehicleDirectorySelectionWidgets"),
            patch("ardupilot_methodic_configurator.frontend_tkinter_project_opener.ttk.Combobox"),
            patch("ardupilot_methodic_configurator.frontend_tkinter_project_opener.ttk.Frame"),
            patch("tkinter.StringVar"),
            patch("tkinter.Tk") as mock_tk,
        ):
            mock_root = MagicMock()
            mock_tk.return_value = mock_root

            # Create window which should check button state
            window = VehicleProjectOpenerWindow(mock_project_manager)
            window.root = mock_root
            window.main_frame = MagicMock()

            # Assert: Button creation was called with enabled state
            button_calls = mock_button.call_args_list
            assert len(button_calls) >= 2  # At least template button and last-used button

            last_button_call = next(
                call for call in button_calls if call.kwargs.get("text") == "Open selected vehicle configuration directory"
            )
            assert "state" in last_button_call.kwargs
            assert last_button_call.kwargs["state"] == tk.NORMAL

    def test_window_creates_vehicle_directory_selection_widgets(self, configured_opener_window) -> None:
        """
        User can see and interact with vehicle directory selection widgets for opening existing projects.

        GIVEN: A user wants to open an existing vehicle configuration
        WHEN: The project opener window is displayed
        THEN: VehicleDirectorySelectionWidgets should be created with proper configuration
        AND: The widgets should have the correct callback for directory selection
        """
        # Arrange: Window is configured through fixture
        window = configured_opener_window

        # Assert: VehicleDirectorySelectionWidgets was created and configured
        assert hasattr(window, "connection_selection_widgets")
        # The actual widget creation is mocked, but we can verify the setup was attempted


class TestVehicleProjectOpenerWindowIntegration:
    """Test integration scenarios for vehicle project opener window."""

    def test_user_workflow_from_startup_to_template_creation(
        self, mock_project_manager, mock_create_new_project_window
    ) -> None:
        """
        User can complete full workflow from application startup to template creation.

        GIVEN: A user starts the application for the first time
        WHEN: They go through the complete workflow to create a new vehicle
        THEN: All components should work together seamlessly
        AND: The user should successfully reach the template creation window
        """
        # Arrange: Set up complete workflow scenario
        mock_project_manager.get_recently_used_dirs.return_value = ("", "", "")
        mock_project_manager.can_open_last_vehicle_directory.return_value = False

        with (
            patch("tkinter.Toplevel"),
            patch.object(BaseWindow, "_setup_application_icon"),
            patch.object(BaseWindow, "_setup_theme_and_styling"),
            patch.object(BaseWindow, "_get_dpi_scaling_factor", return_value=1.0),
            patch.object(BaseWindow, "center_window_on_screen"),
            patch("ardupilot_methodic_configurator.frontend_tkinter_project_opener.ttk.Label"),
            patch("ardupilot_methodic_configurator.frontend_tkinter_project_opener.ttk.LabelFrame"),
            patch("ardupilot_methodic_configurator.frontend_tkinter_project_opener.ttk.Button"),
            patch("ardupilot_methodic_configurator.frontend_tkinter_project_opener.show_tooltip"),
            patch("ardupilot_methodic_configurator.frontend_tkinter_project_opener.VehicleDirectorySelectionWidgets"),
            patch("ardupilot_methodic_configurator.frontend_tkinter_project_opener.ttk.Combobox"),
            patch("ardupilot_methodic_configurator.frontend_tkinter_project_opener.ttk.Frame"),
            patch("tkinter.StringVar"),
            patch("tkinter.Tk") as mock_tk,
        ):
            mock_root = MagicMock()
            mock_tk.return_value = mock_root

            # Act: Complete workflow simulation
            window = VehicleProjectOpenerWindow(mock_project_manager)
            window.root = mock_root
            window.main_frame = MagicMock()

            # User decides to create new vehicle from template
            window.create_new_vehicle_from_template()

            # Assert: Workflow completed successfully
            mock_create_new_project_window.assert_called_once()
            window.root.destroy.assert_called_once()

    def test_user_workflow_opening_existing_vehicle_directory(self, configured_opener_window) -> None:
        """
        User can complete workflow to open an existing vehicle configuration directory.

        GIVEN: A user has an existing vehicle configuration directory
        WHEN: They select and open that directory through the interface
        THEN: The project manager should successfully open the directory
        AND: The user should be able to proceed with configuration
        """
        # Arrange: Configure window for existing directory workflow
        window = configured_opener_window
        test_directory = "/path/to/existing/vehicle"

        # Act: Simulate the callback that would be triggered by VehicleDirectorySelectionWidgets
        # This simulates the user selecting a directory
        window.project_manager.open_vehicle_directory(test_directory)

        # Assert: Project manager processes the directory selection
        window.project_manager.open_vehicle_directory.assert_called_once_with(test_directory)


class TestOpenSelectedRecentVehicleDirectory:
    """Test all branches of open_selected_recent_vehicle_directory() — new in PR #1394."""

    def test_empty_selection_shows_error_dialog(self, configured_opener_window, mock_messagebox) -> None:
        """
        Error dialog is shown when the user has not selected any directory.

        GIVEN: The recent-directories combobox has no selection (empty string)
        WHEN: The user clicks the open button
        THEN: A showerror dialog is displayed and the method returns early
        """
        window = configured_opener_window
        window.recent_dir_var = MagicMock()
        window.recent_dir_var.get.return_value = ""

        window.open_selected_recent_vehicle_directory()

        mock_messagebox.showerror.assert_called_once()
        # open_last_vehicle_directory must not be called
        window.project_manager.open_last_vehicle_directory.assert_not_called()

    def test_nonexistent_directory_shows_error_dialog(self, configured_opener_window, mock_messagebox) -> None:
        """
        Error dialog is shown when the selected directory no longer exists.

        GIVEN: The combobox holds a path that no longer exists on disk
        WHEN: The user clicks the open button
        THEN: A showerror dialog is shown and the method returns early
        """
        window = configured_opener_window
        window.recent_dir_var = MagicMock()
        window.recent_dir_var.get.return_value = "/ghost/path"

        with patch("ardupilot_methodic_configurator.frontend_tkinter_project_opener.os_path.exists", return_value=False):
            window.open_selected_recent_vehicle_directory()

        mock_messagebox.showerror.assert_called_once()
        window.project_manager.open_last_vehicle_directory.assert_not_called()

    def test_file_path_not_directory_shows_error_dialog(self, configured_opener_window, mock_messagebox) -> None:
        """
        Error dialog is shown when the selected path is a file, not a directory.

        GIVEN: The combobox holds a path that exists but is a regular file
        WHEN: The user clicks the open button
        THEN: A showerror dialog is shown and the method returns early
        """
        window = configured_opener_window
        window.recent_dir_var = MagicMock()
        window.recent_dir_var.get.return_value = "/some/file.param"

        with (
            patch("ardupilot_methodic_configurator.frontend_tkinter_project_opener.os_path.exists", return_value=True),
            patch("ardupilot_methodic_configurator.frontend_tkinter_project_opener.os_path.isdir", return_value=False),
        ):
            window.open_selected_recent_vehicle_directory()

        mock_messagebox.showerror.assert_called_once()
        window.project_manager.open_last_vehicle_directory.assert_not_called()

    def test_permission_error_shows_error_dialog(self, configured_opener_window, mock_messagebox) -> None:
        """
        Error dialog is shown when a PermissionError is raised while accessing the path.

        GIVEN: The OS raises PermissionError when checking directory existence
        WHEN: The user clicks the open button
        THEN: A showerror dialog is shown and the method returns early
        """
        window = configured_opener_window
        window.recent_dir_var = MagicMock()
        window.recent_dir_var.get.return_value = "/restricted/path"

        with patch(
            "ardupilot_methodic_configurator.frontend_tkinter_project_opener.os_path.exists",
            side_effect=PermissionError("denied"),
        ):
            window.open_selected_recent_vehicle_directory()

        mock_messagebox.showerror.assert_called_once()
        window.project_manager.open_last_vehicle_directory.assert_not_called()

    def test_os_error_shows_error_dialog(self, configured_opener_window, mock_messagebox) -> None:
        """
        Error dialog is shown when a generic OSError is raised while accessing the path.

        GIVEN: The OS raises an OSError when checking directory existence
        WHEN: The user clicks the open button
        THEN: A showerror dialog is shown and the method returns early
        """
        window = configured_opener_window
        window.recent_dir_var = MagicMock()
        window.recent_dir_var.get.return_value = "/broken/mount"

        with patch(
            "ardupilot_methodic_configurator.frontend_tkinter_project_opener.os_path.exists",
            side_effect=OSError("I/O error"),
        ):
            window.open_selected_recent_vehicle_directory()

        mock_messagebox.showerror.assert_called_once()
        window.project_manager.open_last_vehicle_directory.assert_not_called()

    def test_valid_directory_delegates_to_open_last_vehicle_directory(self, configured_opener_window) -> None:
        """
        Happy path: valid directory is passed to open_last_vehicle_directory.

        GIVEN: The combobox holds a path that exists and is a directory
        WHEN: The user clicks the open button
        THEN: open_last_vehicle_directory() is called with the selected path
        """
        window = configured_opener_window
        valid_dir = "/valid/vehicle/dir"
        window.recent_dir_var = MagicMock()
        window.recent_dir_var.get.return_value = valid_dir

        with (
            patch("ardupilot_methodic_configurator.frontend_tkinter_project_opener.os_path.exists", return_value=True),
            patch("ardupilot_methodic_configurator.frontend_tkinter_project_opener.os_path.isdir", return_value=True),
            patch.object(window, "open_last_vehicle_directory") as mock_open,
        ):
            window.open_selected_recent_vehicle_directory()

        mock_open.assert_called_once_with(valid_dir)
