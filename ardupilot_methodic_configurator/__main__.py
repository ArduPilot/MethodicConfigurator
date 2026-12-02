#!/usr/bin/env python3
# PYTHON_ARGCOMPLETE_OK

"""
The main application file.

Calls six sub-applications:
  1. Check for software updates
  2. Connect to the flight controller and read the parameters
  3. Select the vehicle directory
  4. Component and connection editor for newly created projects
  5. Parameter editor and uploader, with on-demand component editing
  6. Firmware upload, opened on demand from the vehicle directory selection

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2024-2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

import argparse
import atexit
import importlib
import os
import sys
import tempfile
from collections.abc import Callable
from logging import basicConfig as logging_basicConfig
from logging import debug as logging_debug
from logging import error as logging_error
from logging import info as logging_info
from logging import warning as logging_warning
from pathlib import Path
from sys import exit as sys_exit

import argcomplete
from packaging.version import InvalidVersion, Version

from ardupilot_methodic_configurator.stdio_proxy_entrypoint import run_stdio_proxy_if_requested

# The stdio proxy must start before importing the Tk frontend.
if __name__ == "__main__" and run_stdio_proxy_if_requested():
    raise SystemExit(0)

from ardupilot_methodic_configurator import _, __version__
from ardupilot_methodic_configurator.backend_bin_log_validation import validate_bin_log as _run_bin_log_validation
from ardupilot_methodic_configurator.backend_filesystem import (
    LocalFilesystem,
    is_incompatible_parameter_metadata,
    validate_project_vehicle_type,
)
from ardupilot_methodic_configurator.backend_filesystem_freedesktop import FreeDesktop
from ardupilot_methodic_configurator.backend_filesystem_migration import (
    VEHICLE_COMPONENTS_FORMAT_VERSION,
    migrate_vehicle_project_if_needed,
)
from ardupilot_methodic_configurator.backend_filesystem_program_settings import ProgramSettings
from ardupilot_methodic_configurator.backend_flightcontroller import DEVICE_FC_PARAM_FROM_FILE, FlightController
from ardupilot_methodic_configurator.backend_internet import verify_and_open_url, webbrowser_open_url
from ardupilot_methodic_configurator.backend_mcp_server import AmcMcpServer, validate_mcp_runtime
from ardupilot_methodic_configurator.common_arguments import add_common_arguments
from ardupilot_methodic_configurator.data_model_flightcontroller_info import vehicle_type_for_project_validation
from ardupilot_methodic_configurator.data_model_par_dict import ParDict
from ardupilot_methodic_configurator.data_model_parameter_editor import ParameterEditor
from ardupilot_methodic_configurator.data_model_parameter_upgrade import upgrade_parameters_for_firmware_version
from ardupilot_methodic_configurator.data_model_software_updates import UpdateManager, check_for_software_updates
from ardupilot_methodic_configurator.data_model_vehicle_project import VehicleProjectManager
from ardupilot_methodic_configurator.data_model_vehicle_project_creator import VehicleProjectCreationError
from ardupilot_methodic_configurator.frontend_tkinter_component_editor import ComponentEditorWindow
from ardupilot_methodic_configurator.frontend_tkinter_component_editor_base import (
    ComponentEditorCloseAction,
    ComponentEditorCloseResult,
)
from ardupilot_methodic_configurator.frontend_tkinter_connection_selection import ConnectionSelectionWindow
from ardupilot_methodic_configurator.frontend_tkinter_flightcontroller_connection_progress import (
    PROGRESS_FC_INIT_COMPLETE,
    FlightControllerConnectionProgress,
)
from ardupilot_methodic_configurator.frontend_tkinter_flightcontroller_info import FlightControllerInfoWindow
from ardupilot_methodic_configurator.frontend_tkinter_mcp_bridge import TkMcpBridge
from ardupilot_methodic_configurator.frontend_tkinter_parameter_editor import ParameterEditorAction, ParameterEditorWindow
from ardupilot_methodic_configurator.frontend_tkinter_project_opener import VehicleProjectOpenerWindow
from ardupilot_methodic_configurator.frontend_tkinter_show import (
    show_error_message,
    show_warning_message,
)
from ardupilot_methodic_configurator.frontend_tkinter_usage_popup_window import PopupWindow
from ardupilot_methodic_configurator.frontend_tkinter_usage_popup_windows import display_workflow_explanation
from ardupilot_methodic_configurator.plugins import plugin_constants
from ardupilot_methodic_configurator.plugins.plugin_factory import plugin_factory

# pylint: disable=too-many-lines


def register_plugins() -> None:
    r"""
    Register all available plugins with the factory.

    This function explicitly imports and registers plugins, avoiding
    side-effect imports and potential race conditions.

    To add a new plugin, you must touch four places:
      1. ``plugin_constants.py``                          - add a PLUGIN_* constant.
      2. Here (``register_plugins``)                      - import and call its register function.
      3. The plugin's ``frontend_tkinter_*.py`` module    - register its view and data-model factories.
      4. On ``ardupilot_methodic_configurator\configuration_steps_schema.json`` - add the plugin name to
         ``plugin > properties > name > enum`` in the configuration steps schema.
    """
    # Import each plugin lazily and independently. A missing optional dependency or a broken plugin
    # must not prevent the remaining plugins from being registered.
    registrations = (
        ("frontend_tkinter_accelerometer_calibration", "register_accelerometer_calibration_plugin"),
        ("frontend_tkinter_ahrs_orientation", "register_ahrs_orientation_plugin"),
        ("frontend_tkinter_autotune_accel_backoff", "register_autotune_accel_backoff_plugin"),
        ("frontend_tkinter_autotune_gain_backoff", "register_autotune_gain_backoff_plugin"),
        ("frontend_tkinter_battery_monitor", "register_battery_monitor_plugin"),
        ("frontend_tkinter_compass_calibration", "register_compass_calibration_plugin"),
        ("frontend_tkinter_control_surface_setup", "register_control_surface_setup_plugin"),
        ("frontend_tkinter_data_telemetry", "register_data_telemetry_plugin"),
        ("frontend_tkinter_esc_telemetry", "register_esc_telemetry_plugin"),
        ("frontend_tkinter_esc_rpm_scale", "register_esc_rpm_scale_plugin"),
        ("frontend_tkinter_flight_modes", "register_flight_modes_plugin"),
        ("frontend_tkinter_gnss", "register_gnss_plugin"),
        ("frontend_tkinter_level_calibration", "register_level_calibration_plugin"),
        ("frontend_tkinter_motor_test", "register_motor_test_plugin"),
        ("frontend_tkinter_rc_calibration", "register_rc_calibration_plugin"),
        ("frontend_tkinter_rc_receiver", "register_rc_receiver_plugin"),
        ("frontend_tkinter_servo_out", "register_servo_out_plugin"),
        # Add more plugin registrations here in the future
    )
    for module_name, registration_name in registrations:
        module_path = f"ardupilot_methodic_configurator.plugins.{module_name}"
        try:
            plugin_module = importlib.import_module(module_path)
            getattr(plugin_module, registration_name)()
        except Exception as error:  # pylint: disable=broad-exception-caught
            logging_error("Failed to register plugin %s: %s", module_name, error)


def validate_plugin_registration() -> None:
    """Verify all declared plugins register, without creating windows or connecting to a vehicle."""
    register_plugins()
    expected = {
        value for name, value in vars(plugin_constants).items() if name.startswith("PLUGIN_") and isinstance(value, str)
    }
    missing = expected - set(plugin_factory.available_plugins())
    if not expected or missing:
        logging_error("Plugin registration validation failed. Missing plugins: %s", ", ".join(sorted(missing)))
        sys_exit(1)
    logging_info("Validated registration of all %d plugins", len(expected))


def validate_tkinter_runtime() -> None:
    """Verify Tcl, Tk, and ttk initialize using the runtime's bundled library data."""
    from tkinter import Tk, ttk  # pylint: disable=import-outside-toplevel  # noqa: PLC0415

    root = Tk()
    try:
        root.withdraw()
        ttk.Button(root, text="Packaging validation").pack()
        root.update_idletasks()
        tcl_version = root.tk.call("info", "patchlevel")
        tk_version = root.tk.call("package", "require", "Tk")
        tcl_library = root.tk.call("info", "library")
        print(f"Validated Tcl {tcl_version} and Tk {tk_version} (Tcl library: {tcl_library})")  # noqa: T201
    finally:
        root.destroy()


class ApplicationState:  # pylint: disable=too-few-public-methods
    """Data class to hold application state throughout the startup process."""

    def __init__(self, args: argparse.Namespace) -> None:
        self.args = args
        self.flight_controller: FlightController = None  # type: ignore[assignment]
        self.vehicle_type: str = ""
        self.param_default_values: ParDict = ParDict()
        self.local_filesystem: LocalFilesystem = None  # type: ignore[assignment]
        self.vehicle_project_manager: VehicleProjectManager | None = None
        self.param_default_values_dirty: bool = False


def create_argument_parser() -> argparse.ArgumentParser:
    """
    Argument parser to handle the command-line arguments for the script.

    Returns:
        argparse.ArgumentParser: The argument parser object.

    """
    parser = argparse.ArgumentParser(
        description=_(
            "ArduPilot methodic configurator is a simple GUI with a table that lists "
            "parameters. The GUI reads intermediate parameter files from a directory and "
            "displays their parameters in a table. Each row displays the parameter name, "
            "its current value on the flight controller, its new value from the selected "
            'intermediate parameter file, and an "Upload" checkbox. The GUI includes "Upload '
            'selected params to FC" and "Skip" buttons at the bottom. '
            'When "Upload Selected to FC" is clicked, it uploads the selected parameters to the '
            "flight controller. "
            'When "Skip" is pressed, it skips to the next intermediate parameter file. '
            "The process gets repeated for each intermediate parameter file."
        )
    )
    parser = UpdateManager.add_argparse_arguments(parser)
    parser = FlightController.add_argparse_arguments(parser)
    parser = LocalFilesystem.add_argparse_arguments(parser)
    parser = ComponentEditorWindow.add_argparse_arguments(parser)
    parser = ParameterEditorWindow.add_argparse_arguments(parser)
    parser = AmcMcpServer.add_argparse_arguments(parser)
    parser = add_common_arguments(parser)

    argcomplete.autocomplete(parser)
    return parser


def _validate_command_line_args(parser: argparse.ArgumentParser, args: argparse.Namespace) -> None:
    """Reject combinations that are invalid for offline .bin-log imports."""
    if getattr(args, "template_dir", "") and not getattr(args, "bin_log", ""):
        parser.error(_("--template-dir can only be used together with --bin-log"))
    if getattr(args, "bin_log", "") and getattr(args, "device", ""):
        parser.error(_("--device cannot be used together with --bin-log"))
    if getattr(args, "bin_log", "") and getattr(args, "vehicle_type", "") in {"SITL", "AP_Periph"}:
        parser.error(
            _("--vehicle-type {vehicle_type} cannot be used together with --bin-log").format(vehicle_type=args.vehicle_type)
        )


def setup_logging(state: ApplicationState) -> None:
    """
    Set up logging.

    Args:
        state: Application state containing parsed arguments

    """
    logging_basicConfig(level=state.args.loglevel, format="%(asctime)s - %(levelname)s - %(message)s")


def check_updates(state: ApplicationState) -> bool:
    """
    Check for software updates.

    Args:
        state: Application state containing parsed arguments

    Returns:
        True if the application should exit due to updates, False otherwise

    """
    if not state.args.skip_check_for_updates and check_for_software_updates():
        logging_info(_("Will now exit the old software version."))
        return True
    return False


def display_first_use_documentation() -> None:
    """Open documentation in browser."""
    url = (
        "https://ardupilot.github.io/MethodicConfigurator/USECASES.html"
        "#use-the-ardupilot-methodic-configurator-software-for-the-first-time"
    )
    webbrowser_open_url(url=url, new=0, autoraise=True)


def connect_to_fc(args: argparse.Namespace) -> tuple[FlightController, str]:
    """
    Connect to the flight controller and return any connection error string.

    Args:
        args: Parsed command-line arguments

    Returns:
        Tuple of (flight_controller, error_str)

    """
    # Create UI components with automatic cleanup via context manager
    with FlightControllerConnectionProgress() as connection_progress:

        def initialize_and_connect(report: Callable[[int, int], None]) -> tuple[FlightController, str]:
            """Keep blocking FC work off Tk's thread and report normalized progress."""

            def report_init(value: int, total: int) -> None:
                if total > 0:
                    report(value * PROGRESS_FC_INIT_COMPLETE // 100, total)

            def report_connect(value: int, total: int) -> None:
                if total > 0:
                    report(PROGRESS_FC_INIT_COMPLETE + value * (100 - PROGRESS_FC_INIT_COMPLETE) // 100, total)

            report_init(0, 100)
            flight_controller = FlightController(
                reboot_time=args.reboot_time,
                baudrate=args.baudrate,
                progress_callback=report_init,
            )
            report_init(100, 100)
            error_str = flight_controller.connect(args.device, progress_callback=report_connect, log_errors=False)
            report_connect(100, 100)
            return flight_controller, error_str

        flight_controller, error_str = connection_progress.progress_window.run_task(initialize_and_connect)

    return flight_controller, error_str


def resolve_vehicle_type(args: argparse.Namespace, flight_controller: FlightController) -> str:
    """
    Resolve the effective vehicle type from CLI override or FC auto-detection.

    Args:
        args: Parsed command-line arguments
        flight_controller: Connected flight controller instance

    Returns:
        Vehicle type string (possibly empty when unknown)

    """
    vehicle_type = ""  # default to empty string, downstream code will handle unknown vehicle type
    if hasattr(args, "vehicle_type") and args.vehicle_type:
        vehicle_type = args.vehicle_type
        logging_info(_("Vehicle type explicitly set to %s."), vehicle_type)
    elif flight_controller.info.vehicle_type is not None:
        vehicle_type = flight_controller.info.vehicle_type
        logging_debug(_("Vehicle type not set explicitly, auto-detected %s."), vehicle_type)

    return vehicle_type


def connect_to_fc_and_set_vehicle_type(args: argparse.Namespace) -> tuple[FlightController, str]:
    """
    Connect to the FC, handle connection error UI, and resolve vehicle type.

    Args:
        args: Parsed command-line arguments

    Returns:
        Tuple of (flight_controller, vehicle_type)

    """
    flight_controller, error_str = connect_to_fc(args)

    if error_str:
        if args.device and _("No serial ports found") not in error_str:
            logging_error(error_str)
        conn_sel_window = ConnectionSelectionWindow(flight_controller, error_str, default_baudrate=args.baudrate)
        # Set up startup notification for the connection selection window
        FreeDesktop.setup_startup_notification(conn_sel_window.root)  # type: ignore[arg-type]
        conn_sel_window.root.mainloop()

    vehicle_type = resolve_vehicle_type(args, flight_controller)
    return flight_controller, vehicle_type


def get_preferred_vehicle_dir(args: argparse.Namespace) -> Path:
    """Return the preferred vehicle directory from args or current working directory."""
    vehicle_dir = getattr(args, "vehicle_dir", None)
    return Path(vehicle_dir) if vehicle_dir else Path.cwd()


def _is_directory_writable(path: Path) -> bool:
    """
    Check whether a directory is writable by attempting a small write operation.

    On some platforms (notably Windows with UAC), os.access() may report writable
    even when actual file creation fails for normal users.
    """
    if not os.access(path, os.W_OK):
        return False
    try:
        path.mkdir(parents=True, exist_ok=True)
        fd, tmp_path = tempfile.mkstemp(dir=path)
        try:
            os.write(fd, b"test")
            return True
        finally:
            os.close(fd)
            Path(tmp_path).unlink(missing_ok=True)
    except OSError:
        return False


def resolve_writable_vehicle_dir_for_initial_download(preferred_dir: Path) -> Path:
    """
    Return a writable vehicle directory for initial FC parameter download.

    Falls back to ProgramSettings default vehicles directory when preferred_dir is
    not writable, and logs the fallback.
    """
    if _is_directory_writable(preferred_dir):
        return preferred_dir

    fallback_dir = ProgramSettings.get_vehicles_default_dir()
    fallback_dir.mkdir(parents=True, exist_ok=True)
    logging_warning(
        _("Vehicle directory %(old_dir)s is not writable. Using %(new_dir)s instead."),
        {"old_dir": preferred_dir, "new_dir": fallback_dir},
    )
    return fallback_dir


def initialize_flight_controller(state: ApplicationState) -> None:
    """
    Initialize flight controller connection.

    Args:
        state: Application state to populate with initialized objects

    Raises:
        SystemExit: If there's a fatal error reading parameter files

    """
    if getattr(state.args, "bin_log", ""):
        logging_info(_("Creating a vehicle project from a .bin log without connecting to a flight controller."))
        state.flight_controller = FlightController(reboot_time=state.args.reboot_time, baudrate=state.args.baudrate)
        return

    # Connect to the flight controller and read the parameters
    state.flight_controller, state.vehicle_type = connect_to_fc_and_set_vehicle_type(state.args)

    # Get default parameter values from flight controller
    if state.flight_controller.master is not None or state.args.device == DEVICE_FC_PARAM_FROM_FILE:
        vehicle_dir = resolve_writable_vehicle_dir_for_initial_download(get_preferred_vehicle_dir(state.args))
        logging_debug(
            _("Using Vehicle directory %(new_dir)s for initial parameter download."),
            {"new_dir": vehicle_dir},
        )
        fciw = FlightControllerInfoWindow(state.flight_controller, vehicle_dir)
        state.param_default_values = fciw.get_param_default_values()


def initialize_filesystem(state: ApplicationState) -> None:
    """
    Initialize local filesystem.

    Args:
        state: Application state to populate with initialized objects

    Raises:
        SystemExit: If there's a fatal error reading parameter files

    """
    # A .bin import must not inspect or modify the directory from which the command
    # was launched. The import workflow creates its own project and re-initializes
    # this empty filesystem after the log has been parsed.
    if getattr(state.args, "bin_log", ""):
        state.local_filesystem = LocalFilesystem(
            None,  # type: ignore[arg-type]
            state.vehicle_type,
            state.flight_controller.info.flight_sw_version,
            state.args.allow_editing_template_files,
            state.args.save_component_to_system_templates,
        )
        return

    # Check the controller's firmware family before migration or cache deletion.
    project_type = ""
    try:
        if state.flight_controller.master is not None:
            connected_type = vehicle_type_for_project_validation(
                state.flight_controller.info, state.flight_controller.fc_parameters
            )
            project_type = validate_project_vehicle_type(state.args.vehicle_dir, connected_type)
    except (OSError, ValueError) as exp:
        show_error_message(_("Incompatible vehicle project"), str(exp))
        raise

    # Migrate the vehicle project to the latest format version if needed.
    # This must run before LocalFilesystem is created so that parameter files are
    # in their new locations when rename_parameter_files() runs inside re_init().
    if migrate_vehicle_project_if_needed(state.args.vehicle_dir):
        logging_debug(_("Vehicle project migration to format version %d completed"), VEHICLE_COMPONENTS_FORMAT_VERSION)

    # Initialize local filesystem
    try:
        state.local_filesystem = LocalFilesystem(
            state.args.vehicle_dir,
            project_type or state.vehicle_type,
            state.flight_controller.info.flight_sw_version,
            state.args.allow_editing_template_files,
            state.args.save_component_to_system_templates,
        )
    except (OSError, ValueError) as exp:
        show_error_message(_("Fatal error reading parameter files"), f"{exp}")
        raise

    # Write parameter default values if available
    if state.param_default_values:
        state.param_default_values_dirty = state.local_filesystem.set_param_default_values_if_different(
            state.param_default_values
        )


def vehicle_directory_selection(state: ApplicationState) -> VehicleProjectOpenerWindow | None:
    """
    Handle vehicle directory selection if no parameter files are found in the current working directory.

    Args:
        state: Application state containing filesystem and flight controller info

    Returns:
        VehicleProjectOpenerWindow if selection was needed, None otherwise

    """
    state.vehicle_project_manager = VehicleProjectManager(state.local_filesystem, state.flight_controller)
    if not state.vehicle_type:
        logging_debug(
            _(
                "Will present all vehicle templates for all vehicle types since no "
                "FC connected and no explicit vehicle type set on the command line"
            )
        )
    vehicle_dir_window = VehicleProjectOpenerWindow(state.vehicle_project_manager)
    # Set up startup notification for the vehicle directory selection window
    FreeDesktop.setup_startup_notification(vehicle_dir_window.root)  # type: ignore[arg-type]
    vehicle_dir_window.root.mainloop()

    if state.vehicle_project_manager.reset_fc_parameters_to_their_defaults:
        backup_fc_parameters(state)
        success, error_msg = state.flight_controller.reset_all_parameters_to_default_and_reconnect()
        if not success:
            logging_error(_("Failed to reset parameters to defaults: %(error)s"), {"error": error_msg})
        elif state.flight_controller.master is not None or state.args.device == DEVICE_FC_PARAM_FROM_FILE:
            fciw = FlightControllerInfoWindow(state.flight_controller, Path(state.args.vehicle_dir))
            default_values = fciw.get_param_default_values()
            state.param_default_values = ParDict(default_values) if default_values else ParDict()

    return vehicle_dir_window


def create_vehicle_project_from_bin_log(state: ApplicationState) -> str:
    """Create and open a vehicle project directly from the command-line .bin log."""
    state.vehicle_project_manager = VehicleProjectManager(state.local_filesystem, state.flight_controller)
    template_dir = getattr(state.args, "template_dir", "") or None
    expected_vehicle_type = getattr(state.args, "vehicle_type", "") or None
    vehicle_dir = None
    if getattr(state.args, "vehicle_dir_explicit", False):
        vehicle_dir = os.path.expanduser(state.args.vehicle_dir)
    elif getattr(state.args, "vehicle_dir", None) and Path(state.args.vehicle_dir) != Path.cwd():
        # Keep manually constructed Namespaces and callers compatible with the
        # parser's historical current-working-directory default.
        vehicle_dir = os.path.expanduser(state.args.vehicle_dir)
    try:
        new_vehicle_dir = state.vehicle_project_manager.create_new_vehicle_from_bin_log(
            state.args.bin_log,
            template_dir=template_dir,
            vehicle_dir=vehicle_dir,
            expected_vehicle_type=expected_vehicle_type,
        )
    except VehicleProjectCreationError as exc:
        logging_error("%s: %s", exc.title, exc.message)
        logging_debug("", exc_info=exc)
        raise SystemExit(1) from exc
    logging_info(_("Created vehicle project at %s"), new_vehicle_dir)
    return new_vehicle_dir


def create_and_configure_component_editor(
    version: str,
    local_filesystem: LocalFilesystem,
    flight_controller: FlightController,
    vehicle_type: str,
    vehicle_project_manager: VehicleProjectManager | None,
) -> ComponentEditorWindow:
    """
    Create and configure the component editor window.

    Args:
        version: Application version
        local_filesystem: Local filesystem instance
        flight_controller: Flight controller instance
        vehicle_type: Vehicle type string
        vehicle_project_manager: Vehicle project manager instance if any

    Returns:
        Configured ComponentEditorWindow instance

    """
    component_editor_window = ComponentEditorWindow(version, local_filesystem, flight_controller.fc_parameters)

    # Set the detected firmware type before importing FC parameters or creating widgets.
    # Frame-class handling is vehicle-specific: ArduPlane uses Q_FRAME_CLASS, while
    # ArduCopter uses FRAME_CLASS.  The data model also derives the frame-class
    # combobox choices from this value.
    component_editor_window.set_vehicle_type_and_version(vehicle_type, flight_controller.info.flight_sw_version_and_type)

    # Infer component specifications from FC parameters if requested
    if (
        vehicle_project_manager is not None
        and vehicle_project_manager.infer_comp_specs_and_conn_from_fc_params
        and flight_controller.fc_parameters
    ):
        component_editor_window.set_values_from_fc_parameters(flight_controller.fc_parameters, local_filesystem.doc_dict)

    # Configure basic window properties
    component_editor_window.populate_frames()
    component_editor_window.set_fc_manufacturer(flight_controller.info.vendor)
    component_editor_window.set_fc_model(flight_controller.info.firmware_type)
    component_editor_window.set_mcu_series(flight_controller.info.mcu_series)

    # Set configuration template if available
    if vehicle_project_manager and vehicle_project_manager.configuration_template:
        component_editor_window.set_vehicle_configuration_template(vehicle_project_manager.configuration_template)

    return component_editor_window


def should_open_firmware_documentation(flight_controller: FlightController) -> bool:
    """
    Determine if firmware documentation should be opened automatically.

    Args:
        flight_controller: Flight controller instance

    Returns:
        True if documentation should be opened, False otherwise

    """
    return (
        bool(ProgramSettings.get_setting("auto_open_doc_in_browser"))
        and flight_controller.info.firmware_type != _("Unknown")
        and flight_controller.info.firmware_type != ""
    )


def open_firmware_documentation(firmware_type: str) -> bool:
    """
    Open firmware-specific documentation in browser.

    Args:
        firmware_type: Firmware type identifier

    Returns:
        True if documentation was found and opened, False otherwise

    """
    url = f"https://github.com/ArduPilot/ardupilot/blob/master/libraries/AP_HAL_ChibiOS/hwdef/{firmware_type}/README.md"
    url_found = verify_and_open_url(url)

    if not url_found and firmware_type.endswith("-bdshot"):
        # Try without the bdshot suffix
        base_firmware_type = firmware_type[:-7]
        fallback_url = (
            f"https://github.com/ArduPilot/ardupilot/blob/master/libraries/AP_HAL_ChibiOS/hwdef/{base_firmware_type}/README.md"
        )
        url_found = verify_and_open_url(fallback_url)

    return url_found


def run_initial_component_editor(state: ApplicationState) -> None:
    """Run initial component setup with the project-creation preferences."""
    project_manager = state.vehicle_project_manager
    if project_manager is None or not project_manager.is_new_project:
        process_component_editor_results(state.flight_controller, state.local_filesystem)
        return

    # Create and configure the component editor window
    component_editor_window = create_and_configure_component_editor(
        __version__,
        state.local_filesystem,
        state.flight_controller,
        state.local_filesystem.vehicle_type,
        project_manager,
    )

    if should_open_firmware_documentation(state.flight_controller):
        open_firmware_documentation(state.flight_controller.info.firmware_type)

        # Set up startup notification for the component editor window
        FreeDesktop.setup_startup_notification(component_editor_window.root)  # type: ignore[arg-type]

    close_result = _run_component_editor(component_editor_window)
    if close_result.action is ComponentEditorCloseAction.QUIT_WORKFLOW:
        sys_exit(close_result.exit_code)
        return  # pylint: disable=unreachable
    process_component_editor_results(state.flight_controller, state.local_filesystem)


def edit_vehicle_components(state: ApplicationState) -> None:
    """Edit existing components and return without applying creation preferences."""
    window = create_and_configure_component_editor(
        __version__,
        state.local_filesystem,
        state.flight_controller,
        state.local_filesystem.vehicle_type,
        None,
    )
    _run_component_editor(window)
    process_component_editor_results(state.flight_controller, state.local_filesystem)


def _run_component_editor(window: ComponentEditorWindow) -> ComponentEditorCloseResult:
    """Run the component editor and return its close outcome to the application."""
    window.root.mainloop()
    return window.close_result


def process_component_editor_results(
    flight_controller: FlightController,
    local_filesystem: LocalFilesystem,
) -> None:
    """
    Process the results after component editor completion.

    Args:
        flight_controller: Flight controller instance
        local_filesystem: Local filesystem instance

    Raises:
        SystemExit: If there's an error in derived parameters

    """
    # Get existing FC parameters for reference
    fc_param_names: list[str] = []
    if flight_controller.fc_parameters:
        fc_param_names = list(flight_controller.fc_parameters.keys())
    elif local_filesystem.param_default_dict:
        fc_param_names = list(local_filesystem.param_default_dict.keys())

    try:
        component_dependent_param_changes = local_filesystem.calculate_derived_and_forced_param_changes(
            fc_param_names=fc_param_names,
            fc_parameters=flight_controller.fc_parameters or None,  # convert empty dict {} to None to indicate no FC connected
        )
    except ValueError as e:
        error_msg = str(e)
        logging_error(error_msg)
        show_error_message(_("Error in derived parameters"), error_msg)
        sys_exit(1)
        return  # to make the tests work, even though sys_exit is mocked in the tests # pylint: disable=unreachable

    if component_dependent_param_changes:
        simple_gui: bool = ProgramSettings.get_setting("gui_complexity") == "simple"
        msg = (
            _("The component or connection changes you just did will have repercussions on the following parameter files:\n\n")
            + f"{', '.join(component_dependent_param_changes)}\n\n"
            + _("Please review the changes, and upload the updated parameter files to the flight controller.\n")
            + (
                _("If you already uploaded said parameters to the FC, switch to the normal GUI complexity mode\n")
                if simple_gui
                else ""
            )
            + (_("in order to be able to jump to those specific parameter files") if simple_gui else "")
        )

        show_warning_message(_("Component derived param changes"), msg)
        # component_dependent_param_changes will later be re-computed in the data_model_configuration_step.py
        # _create_domain_model_parameters() method.
        # That seems redundant but we need to compute it here in order to know whether to show the warning message
        # and which files are affected by the component changes.
        # But it is not really redundant as derived parameters can depend on FC parameter values and those
        # can change in every step, making it impossible to pre-compute them here.


def write_parameter_defaults(state: ApplicationState) -> None:
    """
    Write parameter default values to file.

    Args:
        state: Application state containing filesystem, parameter

    """
    state.local_filesystem.write_param_default_values_to_file(state.param_default_values)


def backup_fc_parameters(state: ApplicationState) -> None:
    """
    Create backup files of current flight controller parameters.

    Args:
        state: Application state containing flight controller and filesystem

    """
    if state.flight_controller.fc_parameters:
        try:
            # Create initial backup
            state.local_filesystem.backup_fc_parameters_to_file(
                state.flight_controller.fc_parameters,
                "autobackup_00_before_ardupilot_methodic_configurator.param",
                overwrite_existing_file=False,
                even_if_last_uploaded_filename_exists=False,
            )

            # Create incremental backup file
            backup_num = state.local_filesystem.find_lowest_available_backup_number()
            state.local_filesystem.backup_fc_parameters_to_file(
                state.flight_controller.fc_parameters,
                f"autobackup_{backup_num:02d}.param",
                overwrite_existing_file=True,
                even_if_last_uploaded_filename_exists=True,
            )
            logging_info(_("Created backup file autobackup_%02d.param"), backup_num)
        except PermissionError as e:
            logging_error(_("Permission denied when creating backup files: %s"), str(e))
            logging_error(_("Please check file permissions and ensure you have write access to the vehicle directory"))
        except OSError as e:
            if "No space left on device" in str(e) or "28" in str(e):
                logging_error(_("Insufficient disk space to create backup files: %s"), str(e))
                logging_error(_("Please free up disk space and try again"))
            else:
                logging_error(_("Failed to create backup files: %s"), str(e))
        except Exception as e:  # pylint: disable=broad-exception-caught
            logging_error(_("Unexpected error creating backup files: %s"), str(e))


def parameter_editor_and_uploader(state: ApplicationState, mcp_bridge: TkMcpBridge | None = None) -> None:
    """
    Start the parameter editor with the appropriate starting file.

    Args:
        state: Application state containing all necessary objects
        mcp_bridge: Optional bridge for forwarding MCP requests to the editor

    """
    imu_tcal_available = (
        "INS_TCAL1_ENABLE" in state.flight_controller.fc_parameters or not state.flight_controller.fc_parameters
    )
    simple_gui: bool = ProgramSettings.get_setting("gui_complexity") == "simple"
    start_file = state.local_filesystem.get_start_file(state.args.n, imu_tcal_available and not simple_gui)

    # Recreate the parameter data model after each component-editor visit so all
    # component-derived values and evaluator references use the freshly saved data.
    current_file = start_file
    while True:
        parameter_editor = ParameterEditor(
            current_file,
            state.flight_controller,
            state.local_filesystem,
            export_fc_params_missing_or_different=state.args.export_fc_params_missing_or_different,
        )
        window = ParameterEditorWindow(parameter_editor)
        if mcp_bridge:
            mcp_bridge.bind(window)
        try:
            action = window.run()
        finally:
            if mcp_bridge:
                mcp_bridge.unbind(window)
        if action is ParameterEditorAction.FINISHED:
            return

        current_file = parameter_editor.current_file
        edit_vehicle_components(state)


def _run_validation_command() -> bool:
    """Handle packaging validation modes before normal application startup."""
    if sys.argv[1:] == ["--validate-mcp"]:
        validate_mcp_runtime(TkMcpBridge())
        return True
    if sys.argv[1:] == ["--validate-tkinter"]:
        validate_tkinter_runtime()
        return True
    if sys.argv[1:] == ["--validate-plugins"]:
        validate_plugin_registration()
        return True
    if len(sys.argv) == 3 and sys.argv[1] == "--validate-bin-log":
        _run_bin_log_validation(sys.argv[2])
        return True
    return False


def upgrade_project_parameter_files(state: ApplicationState, parameter_files_version: str) -> set[str]:
    """Return changed files to save and retain the source version until the files on disk need no changes."""
    project_file_and_fc_firmware_info_available = (
        state.flight_controller.fc_parameters
        and state.flight_controller.info
        and state.flight_controller.info.flight_sw_version
    )
    if not project_file_and_fc_firmware_info_available:
        return set()
    flight_controller_version = state.flight_controller.info.flight_sw_version.split(" ", maxsplit=1)[0]
    upgraded_files = upgrade_parameters_for_firmware_version(
        parameter_files_version, flight_controller_version, state.local_filesystem.file_parameters
    )
    if upgraded_files:
        return upgraded_files  # Keep the source version to verify the files on reopening.
    try:
        upgrade_is_complete = Version(flight_controller_version) >= Version(parameter_files_version)
    except InvalidVersion:
        upgrade_is_complete = False
    if upgrade_is_complete:
        state.local_filesystem.clear_completed_parameter_upgrade()
    return set()


def start_mcp_server(state: ApplicationState) -> TkMcpBridge | None:
    """Start the optional loopback listener for this application session."""
    args = state.args
    if getattr(args, "mcp_server", False) is True or ProgramSettings.get_setting("mcp_server_enabled") is True:
        try:
            port = args.mcp_port if args.mcp_port is not None else int(str(ProgramSettings.get_setting("mcp_server_port")))
            bridge = TkMcpBridge()
            server = AmcMcpServer(bridge, port)
            server.start()
            bridge.server = server
            atexit.register(server.stop)
            return bridge
        except (OSError, ValueError, OverflowError) as exc:
            logging_error("Cannot start MCP server: %s", exc)
            show_warning_message(_("MCP server"), str(exc))
    return None


def reject_incompatible_parameter_definition(state: ApplicationState) -> None:
    """Remove a master-branch parameter definition file when connected to ArduPilot 4.6.x."""
    if state.flight_controller.fc_parameters and is_incompatible_parameter_metadata(
        state.flight_controller.info.flight_sw_version, state.local_filesystem.doc_dict
    ):
        show_error_message(
            _("Incompatible parameter definition file detected"),
            _(
                "The parameter definition file 'apm.pdef.xml' is incompatible with ArduPilot 4.6.x firmware. "
                "It appears to be from the master branch. The file will be deleted. "
                "Please restart the ArduPilot Methodic Configurator."
            ),
        )
        # delete apm.pdef.xml file as it is from master and not from 4.6.x
        file_path = os.path.join(state.local_filesystem.vehicle_dir, "apm.pdef.xml")
        if os.path.exists(file_path):
            os.remove(file_path)
        sys_exit(1)


def main() -> None:
    """
    Main application entry point.

    Orchestrates the entire application startup process by calling specialized functions
    for each major step.
    """
    if run_stdio_proxy_if_requested() or _run_validation_command():
        return

    parser = create_argument_parser()
    args = parser.parse_args()
    _validate_command_line_args(parser, args)

    # Register plugins early, before any UI creation
    register_plugins()

    # Create desktop icon if needed (only on first run in venv)
    FreeDesktop.create_desktop_icon_if_needed()

    state = ApplicationState(args)

    setup_logging(state)

    # Migrate settings to latest format version (backward compatibility)
    ProgramSettings.migrate_settings_to_latest_version()

    mcp_bridge = start_mcp_server(state)

    # Check for software updates
    if check_updates(state):
        sys_exit(0)  # user asked to update, exit the old version

    # Display workflow explanation popup
    if PopupWindow.should_display("workflow_explanation"):
        popup_window = display_workflow_explanation()
        if popup_window:
            popup_window.root.mainloop()

    if bool(ProgramSettings.get_setting("auto_open_doc_in_browser")):
        display_first_use_documentation()

    initialize_flight_controller(state)

    initialize_filesystem(state)

    if getattr(args, "bin_log", ""):
        create_vehicle_project_from_bin_log(state)
    else:
        # Get the list of intermediate parameter files that will be processed sequentially
        files = list(state.local_filesystem.file_parameters.keys()) if state.local_filesystem.file_parameters else []

        # Handle vehicle directory selection if no vehicle configuration files are present in the current working directory
        if not files:
            vehicle_directory_selection(state)

    # Validate that all configured plugins are registered after the filesystem has loaded configuration steps.
    plugin_factory.validate_configuration_steps(state.local_filesystem.configuration_steps)

    # Metadata refresh can already have saved the FC version in vehicle_components.json.
    # Use the original parameter-file version, including for projects copied from a template.
    parameter_files_version_str = state.local_filesystem.get_parameter_files_firmware_version()
    logging_info(_("Parameter files firmware version from vehicle_components.json: %s"), parameter_files_version_str)

    reject_incompatible_parameter_definition(state)

    run_initial_component_editor(state)

    # Write parameter default values to file if they have been modified
    if state.param_default_values_dirty:
        write_parameter_defaults(state)

    # Create parameter backups
    backup_fc_parameters(state)

    # Save all files changed by the firmware upgrade, including steps the user does not visit.
    upgraded_files = upgrade_project_parameter_files(state, parameter_files_version_str)
    if upgraded_files:
        state.local_filesystem.save_vehicle_params_to_files(sorted(upgraded_files))

    # Start parameter editor
    try:
        parameter_editor_and_uploader(state, mcp_bridge)
    finally:
        if mcp_bridge and mcp_bridge.server:
            mcp_bridge.server.stop()
        state.flight_controller.disconnect()
    sys_exit(0)


if __name__ == "__main__":
    main()
