"""
The business logic for the configuration (parameter editing and uploading).

Contains state information but no GUI code.
Aggregates flight controller and filesystem access in a single interface.
Uses exceptions for error handling, the GUI layer will catch and display them.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2024-2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

import contextlib
import math
import platform
import subprocess
import textwrap
from collections.abc import Callable, Iterable, Mapping
from copy import copy, deepcopy
from csv import writer as csv_writer
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import Enum
from logging import error as logging_error
from logging import exception as logging_exception
from logging import info as logging_info
from logging import warning as logging_warning
from pathlib import Path
from time import perf_counter, time
from typing import Any, Literal, Protocol

from packaging.version import InvalidVersion, Version

from ardupilot_methodic_configurator import _, data_model_parameter_export
from ardupilot_methodic_configurator.backend_filesystem import LocalFilesystem
from ardupilot_methodic_configurator.backend_filesystem_configuration_steps import PhaseData
from ardupilot_methodic_configurator.backend_flightcontroller import FlightController
from ardupilot_methodic_configurator.backend_flightcontroller_business_logic import parameter_requires_reboot
from ardupilot_methodic_configurator.backend_flightcontroller_files import FlightControllerLogFile, LastLogDownloadResult
from ardupilot_methodic_configurator.backend_internet import download_file_from_url, webbrowser_open_url
from ardupilot_methodic_configurator.data_model_ardupilot_parameter import (
    ArduPilotParameter,
    ParameterForcedOrDerivedError,
    ParameterOutOfRangeError,
    ParameterUnchangedError,
)
from ardupilot_methodic_configurator.data_model_configuration_shortcuts import ConfigurationStepShortcuts
from ardupilot_methodic_configurator.data_model_configuration_step import (
    ConfigurationStepProcessor,
    ConnectionRenamePlan,
    SerialDetour,
    mark_serial_protocol_disabled,
    mark_serial_protocol_kept,
    parameter_without_serial_metadata,
    serial_disable_reason,
    serial_kept_reason,
)
from ardupilot_methodic_configurator.data_model_file_upload import (
    FileUploadDisposition,
    FileUploadOutcome,
    FileUploadWorkflow,
    UploadExecutor,
)
from ardupilot_methodic_configurator.data_model_flight_controller_ports import SERIAL_PORTS
from ardupilot_methodic_configurator.data_model_par_dict import (
    MANUAL_OVERRIDE_PREFIX,
    Par,
    ParamFileError,
    ParDict,
    is_within_tolerance,
)
from ardupilot_methodic_configurator.data_model_parameter_conversion import (
    parameters_as_par_dict as convert_parameters_to_par_dict,
)
from ardupilot_methodic_configurator.data_model_rangefinder import (
    RANGEFINDER_SERIAL_PROTOCOL,
    rangefinder_parameter_integer,
    rangefinder_ports_for_type,
)
from ardupilot_methodic_configurator.data_model_safe_evaluator import ConfigurationStepEvalError, safe_evaluate
from ardupilot_methodic_configurator.data_model_staged_parameter_edits import StagedParameterEdits
from ardupilot_methodic_configurator.data_model_upload_selection import UploadSelection
from ardupilot_methodic_configurator.data_model_vehicle_components import ComponentDataModel
from ardupilot_methodic_configurator.data_model_vehicle_components_json_schema import VehicleComponentsJsonSchema
from ardupilot_methodic_configurator.log_analysis.data_model_log_analysis_context import LogAnalysisInputs
from ardupilot_methodic_configurator.log_analysis.utils import APMDoc
from ardupilot_methodic_configurator.plugins.plugin_factory import PluginModelContext, plugin_factory
from ardupilot_methodic_configurator.tempcal_imu import CalibrationError, IMUfit

_ENABLE_PARAMETER_SUFFIXES = ("_EN", "_ENABLE")
_NO_SERIAL_PORT = "None"  # tells the rename plan that no port in the step file belongs to the component


@dataclass
class _RetiredSerialProtocol:
    """The active protocol snapshot and the value kept on the port it left."""

    previous: Par
    kept: Par
    disabled_by_editor: bool


@dataclass(frozen=True)
class PreviousSerialPort:
    """The protocol and disable options for the port a connection change leaves."""

    protocol: Par
    can_disable: bool


class ConnectionChangeDialogs(Protocol):  # pylint: disable=too-few-public-methods
    """Prompts and messages used while applying a proposed connection change."""

    ask_yesno: Callable[[str, str], bool]
    show_warning: Callable[[str, str], None]
    show_error: Callable[[str, str], None]
    show_info: Callable[[str, str], None]


@dataclass(frozen=True)
class ConnectionChange:
    """The effects of a proposed connection change, before editing any rows."""

    old: str
    new: str
    will_rename: bool
    conflicts: tuple[tuple[str, str], ...]
    previous_serial: PreviousSerialPort | None
    has_pending_deletion_conflict: bool = False


@dataclass(frozen=True)
class ComponentEditorDeps:
    """
    Minimal set of collaborators required to construct an embedded component editor.

    Returned by :meth:`ParameterEditor.get_component_editor_deps` so that the GUI
    layer can build a ``ComponentEditorWindow`` without the data model exposing its
    full ``LocalFilesystem`` object as a general-purpose property.
    """

    local_filesystem: LocalFilesystem
    fc_parameters: dict[str, float]


StepMessages = tuple[list[tuple[str, str]], list[tuple[str, str]]]


@dataclass(frozen=True)
class LiveParameterRefresh:
    """Controller replies and new step messages from a live parameter batch."""

    values: dict[str, float | None]
    step_messages: StepMessages | None


# Type aliases for callback functions used in workflow methods
AskConfirmationCallback = Callable[[str, str], bool]  # (title, message) -> bool
SelectFileCallback = Callable[[str, list[str]], str | None]  # (title, filetypes) -> Optional[filename]
ShowWarningCallback = Callable[[str, str], None]  # (title, message) -> None
ShowErrorCallback = Callable[[str, str], None]  # (title, message) -> None
ShowInfoCallback = Callable[[str, str], None]  # (title, message) -> None
AskRetryCancelCallback = Callable[[str, str], bool]  # (title, message) -> bool
ExperimentChoice = Literal["close", True, False]
ExperimentChoiceCallback = Callable[[str, str, list[str]], ExperimentChoice]
# "deferred" means the copy decision is postponed; the caller must finish the change later
FcCopyOutcome = Literal["close", True, False, "deferred"]


def _create_progress_callback_factory(progress_callback: Callable | None) -> Callable[[], Callable | None]:
    return lambda: progress_callback


class OperationNotPossibleError(Exception):
    """Raised when an operation cannot be performed due to missing prerequisites or state."""


class InvalidParameterNameError(Exception):
    """Raised when a parameter name is invalid or already exists."""


class ParameterValueUpdateStatus(Enum):
    """Possible outcomes when updating a parameter value."""

    UPDATED = "updated"
    UNCHANGED = "unchanged"
    ERROR = "error"
    CONFIRM_OUT_OF_RANGE = "confirm_out_of_range"


@dataclass
class ParameterValueUpdateResult:
    """Presenter-friendly response describing the outcome of a parameter update attempt."""

    status: ParameterValueUpdateStatus
    title: str | None = None
    message: str | None = None


@dataclass(frozen=True)
class FcParameterCopyResult:
    """Counts describing the outcome of copying flight-controller values."""

    copied: int = 0
    unchanged: int = 0
    failed: int = 0


# pylint: disable=too-many-lines


class ParameterEditor:  # pylint: disable=too-many-public-methods, too-many-instance-attributes
    """
    Manages configuration state, including flight controller and filesystem access.

    This class aggregates the flight controller and filesystem access to provide a unified interface
    for managing configuration state. It holds protected references to the flight controller and filesystem,
    and provides methods to interact with them.
    """

    # Maximum number of parameters for bulk add warning threshold.
    # When more than these parameters are selected for bulk addition, the user will be warned.
    # This threshold prevents users from being overwhelmed by accidentally adding
    # too many parameters at once, leading to difficulty tracking changes and slowing the GUI.
    # 15 is chosen as a balance between convenience
    # and safety, allowing batch operations while maintaining user control.
    MAX_BULK_ADD_SUGGESTIONS = 15

    def __init__(
        self,
        current_file: str,
        flight_controller: FlightController,
        filesystem: LocalFilesystem,
        export_fc_params_missing_or_different: bool = False,
        *,
        parameter_download_dir: Path | None = None,
    ) -> None:
        self.upload_selection = UploadSelection()
        self.current_file = current_file
        self._step_shortcuts = ConfigurationStepShortcuts(filesystem)
        self._flight_controller = flight_controller
        self._local_filesystem = filesystem
        self._protect_loaded_steps = True
        self._parameter_download_dir = parameter_download_dir
        self._config_step_processor = ConfigurationStepProcessor(self._local_filesystem)
        self._should_export_fc_params_diff = export_fc_params_missing_or_different
        self._file_upload_workflow = FileUploadWorkflow(
            self._local_filesystem.vehicle_configuration_file_size,
            lambda: self._flight_controller.master is not None,
            self._flight_controller.check_file_upload,
            self._flight_controller.upload_file_if_needed,
        )

        # Calibration callbacks use the dictionary identity to detect navigation during a download.
        self.current_step_parameters: dict[str, ArduPilotParameter] = {}

        # Track parameters added by user (not in original file) or renamed by the system in the current configuration step
        self._added_parameters: set[str] = set()

        # Track parameters deleted by user (were in original file) or renamed by the system in the current configuration step
        self._deleted_parameters: set[str] = set()
        self._staged_edits = StagedParameterEdits()
        self._autoimported_parameters: set[str] = set()
        # Connection for the rows currently on screen, before component edits take effect.
        self._step_connection = ""
        # The rangefinder's serial port in the step file when its component has no connection, otherwise empty.
        self._unset_component_port = ""
        self._serial_detour: SerialDetour | None = None
        self._active_serial_protocol_restored = False

        # Parameters the firmware reported as non-existent for the current step.
        self._parameters_absent_from_firmware: set[str] = set()

        # Connection renames applied for the current step: original_file_param_name → current renamed name.
        # A rebuild uses it to carry unsaved edits of a renamed row over to its new name.
        self._connection_renames: dict[str, str] = {}

        # Protocol rows of serial ports the user left in the current step: name → (value before leaving, value kept).
        # The kept value stays on the old port's name while the rest of its settings follow the new connection.
        self._retired_serial_protocols: dict[str, _RetiredSerialProtocol] = {}

        self._at_least_one_changed = False

        self._last_time_asked_to_save: float = 0
        self._last_prompt_state: tuple[ParDict, dict[str, Any]] | None = None
        self._step_ui_messages: tuple[set[tuple[str, str]], set[tuple[str, str]]] = (set(), set())

    @classmethod
    def for_standalone_file_browser(
        cls, flight_controller: FlightController, filesystem: LocalFilesystem
    ) -> "ParameterEditor":
        """Create a browser model whose cached steps can be replaced by downloads."""
        editor = cls("", flight_controller, filesystem)
        editor._protect_loaded_steps = False
        return editor

    @classmethod
    def for_connected_flight_controller(
        cls,
        flight_controller: FlightController,
        vehicle_dir: str,
        vehicle_type_override: str = "",
        *,
        parameter_download_dir: Path | None = None,
    ) -> "ParameterEditor":
        """Create a standalone parameter model with FC values and matching pdef metadata."""
        vehicle_path = Path(vehicle_dir)
        download_path = parameter_download_dir or vehicle_path
        fc_parameters, default_parameters = flight_controller.download_params(
            parameter_values_filename=download_path / "complete.param",
            parameter_defaults_filename=download_path / "00_default.param",
        )
        if not fc_parameters:
            msg = _("Could not download parameters from the flight controller.")
            raise ValueError(msg)

        vehicle_info = flight_controller.info
        vehicle_type = vehicle_type_override or vehicle_info.vehicle_type or ""
        firmware_version = vehicle_info.flight_sw_version or ""
        filesystem = LocalFilesystem.for_external_parameter_file(
            vehicle_dir,
            vehicle_type,
            firmware_version,
            default_parameters,
        )
        return cls("", flight_controller, filesystem, parameter_download_dir=download_path)

    # frontend_tkinter_parameter_editor.py API start
    @property
    def flight_controller(self) -> FlightController:
        """Shared connection facade for embedded flight-controller sub-applications."""
        return self._flight_controller

    @property
    def connected_vehicle_type(self) -> str:
        return (
            getattr(self._flight_controller.info, "vehicle_type", "")
            if hasattr(self._flight_controller, "info") and self._flight_controller.info is not None
            else ""
        )

    @property
    def is_fc_connected(self) -> bool:
        return self._flight_controller.master is not None and bool(self._flight_controller.fc_parameters)

    @property
    def is_fc_link_connected(self) -> bool:
        """Whether a controller transport exists, independently of parameter download."""
        return self._flight_controller.master is not None

    def get_fc_banner_text(self) -> list[str]:
        """Return the latest flight-controller banner text."""
        return self._flight_controller.banner_text_buffer

    def get_fc_status_text(self) -> list[str]:
        """Return newest-first flight-controller STATUSTEXT lines with local arrival times."""
        return self._flight_controller.status_text_display_buffer

    def poll_fc_status_text(self) -> list[str]:
        """Refresh diagnostics while the modal diagnostics view owns the connection."""
        self._flight_controller.poll_status_text()
        return self._flight_controller.status_text_display_buffer

    @property
    def supports_fc_parameter_presence_check(self) -> bool:
        """Probe N/A rows only on connected firmware 4.7+, which can report PARAM_ERROR."""
        if not self.is_fc_connected:
            return False
        try:
            return Version(self._flight_controller.info.flight_sw_version) >= Version("4.7.0")
        except InvalidVersion:
            return False

    def get_nonexistent_fc_parameters(
        self, param_names: list[str], timeout: float = 2.0, *, cancellation_requested: Callable[[], bool] | None = None
    ) -> set[str]:
        """
        Return names the FC explicitly reports as not existing.

        Parameters that time out are intentionally not returned: older firmware
        cannot make the absence distinction, and hidden parameter groups must
        remain visible when their status is inconclusive.
        """
        return self._flight_controller.get_nonexistent_parameters(
            param_names, timeout, cancellation_requested=cancellation_requested
        )

    def get_fc_parameter_presence_candidates(self) -> set[str]:
        """Include declared and file parameters before FC-dependent rules can remove them."""
        names = set(self.current_step_parameters)
        names.update(self._local_filesystem.file_parameters.get(self.current_file, {}))
        step = self._local_filesystem.configuration_steps.get(self.current_file, {})
        for section in ("forced_parameters", "derived_parameters", "add_parameters", "delete_parameters"):
            names.update(step.get(section, {}))
        return names.difference(self.fc_parameters)

    def has_absent_parameters_with_fc_value(self) -> bool:
        """Return True when the FC now provides a value for a parameter previously reported absent."""
        return not self._parameters_absent_from_firmware.isdisjoint(self.fc_parameters)

    def is_parameter_confirmed_absent_from_fc(self, name: str) -> bool:
        """Check for an explicit absence reply from the current controller."""
        return self.is_fc_link_connected and name in self._parameters_absent_from_firmware and name not in self.fc_parameters

    def reconcile_live_parameter_replies(self, values: dict[str, float | None]) -> LiveParameterRefresh:
        """Merge replies even from interrupted batches, keeping cached values for unanswered names."""
        received = {name: value for name, value in values.items() if value is not None}
        if not received:
            return LiveParameterRefresh(values, None)
        self.fc_parameters.update(received)
        errors, infos = self.rebuild_current_step_parameters()
        return LiveParameterRefresh(values, (errors, [*infos, *self.new_final_row_infos()]))

    def reconcile_fc_parameter_snapshot(self, snapshot: Mapping[str, float] | None = None) -> StepMessages | None:
        """Refresh FC cells and recalculate the open project step from a complete download."""
        fc_values = self.fc_parameters if snapshot is None else snapshot
        for name, row in self.current_step_parameters.items():
            row.set_fc_value(fc_values.get(name))
        if self.has_absent_parameters_with_fc_value() or (
            self._flight_controller.parameter_download_complete and self.current_file in self._local_filesystem.file_parameters
        ):
            return self.rebuild_current_step_parameters()
        return None

    def rebuild_current_step_parameters(self, absent_names: Iterable[str] = ()) -> StepMessages:
        """
        Re-run the step-load logic after component data or FC parameters changed, retaining unsaved user changes.

        Derived, forced, added, deleted and renamed rows are decided only by the step-load code; the user's edits,
        additions and deletions are captured beforehand and re-applied afterwards.

        Args:
            absent_names: Parameters the firmware just reported as non-existent. A script upload or
                pending enable change can keep them in the step until they become available.

        Returns:
            Only the (errors, infos) messages that were not already reported for this step.

        """
        self._parameters_absent_from_firmware.update(absent_names)
        self._parameters_absent_from_firmware.difference_update(self.fc_parameters)
        self._snapshot_retired_serial_protocol_edits()
        edits = self._staged_edits.snapshot(
            self.current_step_parameters,
            renames=self._connection_renames,
            autoimported=self._autoimported_parameters,
            retained_protocols=self._retired_serial_protocols,
        )
        previous_errors, previous_infos = self._step_ui_messages
        errors, infos = self._rebuild_step_for_connection()
        for name, retirement in self._retired_serial_protocols.items():
            if not self._apply_retired_serial_protocol(name, retirement.previous, retirement.kept):
                logging_warning("Could not restore the serial protocol on %s.", name)
        self._staged_edits.restore_values(
            self.current_step_parameters,
            edits,
            renames=self._connection_renames,
            retained_protocols=self._retired_serial_protocols,
        )
        self._delete_parameters_absent_from_firmware()
        self._step_ui_messages = (previous_errors | set(errors), previous_infos | set(infos))
        return (
            [message for message in errors if message not in previous_errors],
            [message for message in infos if message not in previous_infos],
        )

    def _final_row_infos(self) -> list[tuple[str, str]]:
        """Messages that depend on the step's final rows, including restored unsaved edits."""
        if not self._is_rangefinder_step():
            return []
        warnings = (
            self._config_step_processor.rangefinder_pwm_type_warning(self.current_step_parameters),
            self._config_step_processor.rangefinder_port_order_warning(self.current_step_parameters, self.fc_parameters),
        )
        return [warning for warning in warnings if warning is not None]

    def new_final_row_infos(self) -> list[tuple[str, str]]:
        """
        Messages about the step's final rows that were not reported yet.

        Call it after a rebuild, once the user has also answered whether to disable the old serial port.
        """
        reported_infos = self._step_ui_messages[1]
        infos = [message for message in self._final_row_infos() if message not in reported_infos]
        reported_infos.update(infos)
        return infos

    def _restore_unsaved_parameter_membership(self) -> None:
        """Reapply explicit adds and deletes after recomputing the step's automatic changes."""
        file_parameters = self._local_filesystem.file_parameters.get(self.current_file, ParDict())
        fc_parameters = self.fc_parameters
        self._staged_edits.restore_added_rows(
            self.current_step_parameters,
            fc_parameters,
            lambda name, baseline: self._config_step_processor.create_ardupilot_parameter(
                name, baseline, self.current_file, fc_parameters
            ),
        )
        for name in self._staged_edits.deleted_names():
            self._remove_parameter_from_current_step(name)
        for name in self._staged_edits.added_names():
            self._deleted_parameters.discard(name)
            if name not in file_parameters:
                self._added_parameters.add(name)

    @property
    def fc_parameters(self) -> dict[str, float]:
        return (
            self._flight_controller.fc_parameters
            if hasattr(self._flight_controller, "fc_parameters") and self._flight_controller.fc_parameters is not None
            else {}
        )

    @property
    def is_mavftp_supported(self) -> bool:
        return (
            getattr(self._flight_controller.info, "is_mavftp_supported", False)
            if hasattr(self._flight_controller, "info") and self._flight_controller.info is not None
            else False
        )

    def handle_imu_temperature_calibration_workflow(  # pylint: disable=too-many-arguments, too-many-positional-arguments
        self,
        selected_file: str,
        ask_user_confirmation: AskConfirmationCallback,
        select_file: SelectFileCallback,
        show_warning: ShowWarningCallback,
        show_error: ShowErrorCallback,
        get_progress_callback: Callable[[], Callable | None] | None = None,
        show_figures: Callable[[list], None] | None = None,
    ) -> bool:
        """
        Complete IMU temperature calibration workflow with user interaction via callbacks.

        This method orchestrates the entire IMU calibration workflow including user confirmation,
        file selection, warnings, error handling, and the actual calibration through injected
        callback functions. This allows the business logic to be separated from GUI implementation details.

        Args:
            selected_file: The current parameter file being processed.
            ask_user_confirmation: Callback function for asking yes/no questions.
            select_file: Callback function for file selection dialog.
            show_warning: Callback function for showing warning messages.
            show_error: Callback function for showing error messages.
            get_progress_callback: Optional factory function that creates and returns a progress callback.
            show_figures: Optional callback that displays the result figures.

        Returns:
            bool: True if calibration was performed successfully, False otherwise.

        """
        # Check if IMU temperature calibration should be offered for this file
        tempcal_imu_result_param_filename, tempcal_imu_result_param_fullpath = (
            self._local_filesystem.tempcal_imu_result_param_tuple()
        )
        if selected_file != tempcal_imu_result_param_filename:
            return False

        # Ask user for confirmation using injected callback
        confirmation_msg = _(
            "The new calibration results will update {tempcal_imu_result_param_filename}.\n"
            "Do you want to provide a .bin log file and\n"
            "run the IMU temperature calibration using it?"
        ).format(tempcal_imu_result_param_filename=tempcal_imu_result_param_filename)

        if not ask_user_confirmation(_("IMU temperature calibration"), confirmation_msg):
            return False

        # Select log file using injected callback
        log_file = select_file(_("Select ArduPilot binary log file"), ["*.bin", "*.BIN"])

        if not log_file:
            return False  # User cancelled file selection

        # Show warning using injected callback
        show_warning(
            _("IMU temperature calibration"),
            _("Please wait, this can take a really long time and\nthe GUI will be unresponsive until it finishes."),
        )

        # Perform the actual IMU temperature calibration
        result = None
        try:
            result = IMUfit(
                logfile=log_file,
                outfile=tempcal_imu_result_param_fullpath,
                figpath=self._local_filesystem.vehicle_dir,
                progress_callback=get_progress_callback() if get_progress_callback else None,
                show_figures=show_figures,
            )
        except CalibrationError as e:
            show_error(_("Error while performing the calibration itself"), f"{e}")
        finally:
            # Reload whatever happened, even an error nobody expected: it costs little and the editor
            # must never keep values that differ from the files
            self._reload_parameter_files(show_error)

        if result is None:
            return False
        for warning in result.warnings:
            show_warning(_("IMU temperature calibration"), warning)
        return True

    def _reload_parameter_files(self, show_error: ShowErrorCallback) -> None:
        """Read the parameter files again, reporting a failure to the user before raising it."""
        try:
            self._local_filesystem.file_parameters = self._local_filesystem.read_params_from_files()
        except ParamFileError as exp:
            show_error(_("Fatal error reading parameter files"), f"{exp}")
            raise

    def _should_copy_fc_values_to_file(self, selected_file: str) -> tuple[bool, dict | None, str | None]:
        """
        Check if flight controller values should be copied to the specified file.

        Args:
            selected_file: The file to check for copying requirements.

        Returns:
            tuple: (should_copy, relevant_fc_params, auto_changed_by) - should_copy indicates if copy is needed,
                   relevant_fc_params contains the parameters to copy if needed,
                   auto_changed_by contains the tool name that requires external changes.

        """
        auto_changed_by = self._local_filesystem.auto_changed_by(selected_file)
        if auto_changed_by and self._flight_controller.fc_parameters:
            # Filter relevant FC parameters for this file
            relevant_fc_params = {
                key: value
                for key, value in self._flight_controller.fc_parameters.items()
                if key in self.current_step_parameters
            }
            return True, relevant_fc_params, auto_changed_by
        return False, None, auto_changed_by

    def _update_parameters_from_fc_values(self, relevant_fc_params: dict[str, float]) -> FcParameterCopyResult:
        """
        Update in-memory parameter values from flight controller values.

        This method updates the ArduPilotParameter objects in current_step_parameters
        with values from the flight controller. The updated values are held in memory
        and will be saved to the parameter file later when the user either:
        - Uploads parameters to the FC (via upload button)
        - Skips to the next parameter file (via skip button)

        At that point, the user will be prompted to save changes to file if any
        parameters have been modified.

        Args:
            relevant_fc_params: Dictionary of parameter names and FC values to copy.

        Returns:
            FcParameterCopyResult: Counts of copied, unchanged, and failed parameter values.

        Note:
            This method bypasses range checking since values came from the FC and were
            already accepted there. The GUI table view immediately reflects the copied
            FC values, and subsequent dirty-state tracking operates on the updated state.

        """
        params_copied = 0
        params_unchanged = 0
        params_failed = 0
        for param_name, value in relevant_fc_params.items():
            param = self.current_step_parameters.get(param_name)
            if param is None:
                logging_error(_("Parameter %s not in current step parameters"), param_name)
                params_failed += 1
                continue
            try:
                param.set_new_value(str(value), ignore_out_of_range=True)
                params_copied += 1
            except ParameterUnchangedError:
                params_unchanged += 1
            except ParameterOutOfRangeError:
                # Log warning but accept FC value anyway since it came from FC
                logging_warning(
                    _("Parameter {parameter} value {value} is out of range but accepted from FC").format(
                        parameter=param_name, value=value
                    )
                )
                params_copied += 1
            except ParameterForcedOrDerivedError as exc:
                logging_warning(
                    _("Parameter {parameter} could not be updated because it is forced or derived: {error}").format(
                        parameter=param_name, error=exc
                    )
                )
                params_failed += 1
            except (ValueError, TypeError):
                logging_exception(
                    _("Failed to update in-memory value for {parameter} after FC copy").format(parameter=param_name)
                )
                params_failed += 1
        return FcParameterCopyResult(params_copied, params_unchanged, params_failed)

    def update_parameters_from_fc_values(self, relevant_fc_params: dict[str, float] | None = None) -> FcParameterCopyResult:
        """
        Copy flight-controller values into the active step's new values.

        If no parameter subset is provided, all current-step parameters available from the
        flight controller are copied. A subset can be provided by workflows that already
        filtered the parameters, such as external-tool readback.
        """
        if relevant_fc_params is None:
            relevant_fc_params = {
                param_name: self.fc_parameters[param_name]
                for param_name in self.current_step_parameters
                if param_name in self.fc_parameters
            }
        return self._update_parameters_from_fc_values(relevant_fc_params)

    def find_other_steps_with_stale_calibration_values(self, fc_values: dict[str, float]) -> list[str]:
        """List other project steps whose saved values differ from calibrated FC values; never change them."""
        stale_files: list[str] = []
        for filename, parameters in self._local_filesystem.file_parameters.items():
            if filename == self.current_file:
                continue
            if any(
                name in parameters and not is_within_tolerance(parameters[name].value, value)
                for name, value in fc_values.items()
            ):
                stale_files.append(filename)
        return stale_files

    def handle_copy_fc_values_workflow(
        self,
        selected_file: str,
        ask_user_choice: ExperimentChoiceCallback,
        show_info: ShowInfoCallback,
    ) -> ExperimentChoice:
        """
        Handle the complete workflow for copying FC values to file with user interaction.

        Args:
            selected_file: The configuration file to potentially update.
            ask_user_choice: Callback to ask user for choice (Yes/No/Close).
            show_info: Callback to show information messages.

        Returns:
            ExperimentChoice: "close" if user chose to close, True if copied, False if no copy.

        """
        should_copy, relevant_fc_params, auto_changed_by = self._should_copy_fc_values_to_file(selected_file)
        if should_copy and relevant_fc_params and auto_changed_by:
            msg = _(
                "This configuration step requires external changes by: {auto_changed_by}\n\n"
                "The external tool experiment procedure is described in the tuning guide.\n\n"
                "Choose an option:\n"
                "* CLOSE - Close the application and go perform the experiment\n"
                "* YES - Copy current FC values to {selected_file} (if you've already completed the experiment)\n"
                "* NO - Continue without copying values (if you haven't performed the experiment yet,"
                " but know what you are doing)"
            ).format(auto_changed_by=_(auto_changed_by), selected_file=selected_file)

            user_choice = ask_user_choice(_("Update file with values from FC?"), msg, [_("Close"), _("Yes"), _("No")])

            if user_choice is True:  # Yes option
                copy_result = self.update_parameters_from_fc_values(relevant_fc_params)
                if copy_result.copied:
                    show_info(
                        _("Parameters copied"),
                        _("FC values have been copied to {selected_file}").format(selected_file=selected_file),
                    )
                elif copy_result.unchanged and not copy_result.failed:
                    show_info(
                        _("Parameters already up to date"),
                        _("FC values already match {selected_file}.").format(selected_file=selected_file),
                    )
                else:
                    show_info(
                        _("No parameters copied"),
                        _("No FC values could be copied to {selected_file}.").format(selected_file=selected_file),
                    )
            return user_choice
        return False

    def _handle_file_jump_workflow(
        self,
        selected_file: str,
        gui_complexity: str,
        ask_user_confirmation: AskConfirmationCallback,
        before_switch: Callable[[], None] | None = None,
    ) -> str:
        """
        Handle the complete workflow for file jumping with user interaction.

        Args:
            selected_file: The current configuration file.
            gui_complexity: The GUI complexity setting ("simple" or other).
            ask_user_confirmation: Callback to ask user for confirmation.
            before_switch: Check the request before committing the selected route.

        Returns:
            str: The destination file to jump to, or the original file if no jump.

        """
        # Select on a copy so an expired request cannot replace the accepted continuation.
        shortcuts = copy(self._step_shortcuts)
        destination = shortcuts.select(selected_file, ask_user_confirmation, automatic=gui_complexity == "simple")
        if before_switch is not None:
            before_switch()
        self._step_shortcuts = shortcuts
        return destination

    def _save_prompt_state(self) -> tuple[ParDict, dict[str, Any]]:
        return self.get_parameters_as_par_dict(), self.get_vehicle_components()

    def handle_write_changes_workflow(
        self,
        annotate_params_into_files: bool,
        ask_user_confirmation: AskConfirmationCallback,
    ) -> bool:
        """
        Handle the workflow for writing changes to intermediate parameter file.

        Args:
            at_least_one_param_edited: Whether any parameters have been edited.
            annotate_params_into_files: Whether to annotate documentation into files.
            ask_user_confirmation: Callback to ask user for confirmation.

        Returns:
            bool: True if changes were written, False otherwise.

        """
        elapsed_since_last_ask = time() - self._last_time_asked_to_save
        # Suppress duplicate handoff prompts only for the edits the user already reviewed.
        if elapsed_since_last_ask <= 1.0 and self._last_prompt_state == self._save_prompt_state():
            return False
        # If annotate parameters into files is true, we always need to write to file, because
        # the parameter metadata might have changed, or not be present in the file.
        has_param_changes = self._has_unsaved_changes() or annotate_params_into_files
        if has_param_changes:
            prompt_state = self._save_prompt_state()
            msg = _("Do you want to write the changes to the {current_filename} file?").format(
                current_filename=self.current_file
            )
            should_save = ask_user_confirmation(_("One or more parameters have been edited"), msg)
            if should_save:
                self._export_current_file(annotate_doc=annotate_params_into_files)
                # Permission already granted — save component data silently alongside params
                if self._has_component_unsaved_changes():
                    self.save_vehicle_components()
            elif self._has_component_unsaved_changes():
                # User declined to save param changes; still ask about component changes
                comp_msg = _("Do you want to save the component data changes to vehicle_components.json?")
                if ask_user_confirmation(_("Component data has been edited"), comp_msg):
                    self.save_vehicle_components()
                else:
                    self.revert_vehicle_components()

            # Update timestamp regardless of user's answer to prevent duplicate prompts
            self._last_prompt_state = prompt_state
            self._last_time_asked_to_save = time()
            return should_save

        if self._has_component_unsaved_changes():
            prompt_state = self._save_prompt_state()
            msg = _("Do you want to save the component data changes to vehicle_components.json?")
            should_save = ask_user_confirmation(_("Component data has been edited"), msg)
            if should_save:
                self.save_vehicle_components()
            else:
                self.revert_vehicle_components()

            self._last_prompt_state = prompt_state
            self._last_time_asked_to_save = time()
            return should_save

        return False

    def handle_param_file_change_workflow(  # pylint: disable=too-many-arguments, too-many-positional-arguments, too-many-locals # noqa: PLR0913, PLR0917, RUF100
        self,
        selected_file: str,
        forced: bool,
        gui_complexity: str,
        auto_open_documentation: bool,
        handle_imu_temp_cal: Callable[[str], None],
        handle_copy_fc_values: Callable[[str], FcCopyOutcome],
        handle_upload_file: Callable[[str], bool],
        ask_confirmation: AskConfirmationCallback,
        show_error: ShowErrorCallback,
        show_info: ShowInfoCallback,
        before_switch: Callable[[], None] | None = None,
    ) -> tuple[str, bool]:
        """
        Handle the complete workflow when parameter file selection changes.

        This method orchestrates all the steps that need to happen when switching
        to a different parameter file, including:
        - IMU temperature calibration check
        - File jumping
        - Documentation opening
        - FC values copy check
        - File download/upload

        Args:
            selected_file: The newly selected parameter file.
            forced: Whether to force the workflow even if file hasn't changed.
            gui_complexity: The GUI complexity setting ("simple" or other).
            auto_open_documentation: Whether to automatically open documentation.
            handle_imu_temp_cal: Callback to handle IMU temperature calibration.
            handle_copy_fc_values: Callback to handle copying FC values to file.
            handle_upload_file: Callback to handle file upload.
            ask_confirmation: Callback to ask user for confirmation.
            show_error: Callback to show error messages.
            show_info: Callback to show information messages.
            before_switch: Optional guard to run immediately before changing the current step.

        Returns:
            tuple: (final_selected_file, should_continue) - The final file after any jumps,
                   and whether to continue with the workflow (False means user wants to close).

        """
        # If file hasn't changed and not forced, skip the workflow
        if self.current_file == selected_file and not forced:
            return selected_file, True

        # The previous save prompt belongs to the transition, even if a jump or switch is cancelled.
        self._last_time_asked_to_save = 0

        # Handle IMU temperature calibration workflow
        handle_imu_temp_cal(selected_file)

        # Handle file jumping
        next_file = self._handle_file_jump_workflow(selected_file, gui_complexity, ask_confirmation, before_switch)
        if self.current_file != next_file:
            self.upload_selection.reset()
        self.current_file = next_file

        # Open documentation if configured
        if auto_open_documentation or gui_complexity == "simple":
            self.open_documentation_in_browser(self.current_file)

        # Process configuration step and create domain model parameters
        self._parameters_absent_from_firmware.clear()
        self._staged_edits.reset()
        self._retired_serial_protocols.clear()
        self._step_connection = ""
        self._active_serial_protocol_restored = False
        self._load_serial_detour()
        self.current_step_parameters = {}
        (ui_errors, ui_infos) = self._repopulate_configuration_step_parameters()
        ui_infos = [*ui_infos, *self._final_row_infos()]
        self._remember_step_connection()
        self._step_ui_messages = (set(ui_errors), set(ui_infos))

        for title, msg in ui_errors:
            show_error(title, msg)
        for title, msg in ui_infos:
            show_info(title, msg)

        # Handle copying FC values to file, can only be done after repopulate
        result = handle_copy_fc_values(self.current_file)
        if result == "close":
            # User wants to close application
            if self.is_fc_connected:
                self._flight_controller.disconnect()
            return self.current_file, False

        if result == "deferred":
            # The caller completes the change via complete_param_file_change() once its deferred work is done
            return self.current_file, True

        self.complete_param_file_change(self.current_file, ask_confirmation, show_error, handle_upload_file)
        return self.current_file, True

    def complete_param_file_change(
        self,
        selected_file: str,
        ask_confirmation: AskConfirmationCallback,
        show_error: ShowErrorCallback,
        handle_upload_file: Callable[[str], bool],
    ) -> None:
        """Download the step's remote files and upload the local ones to the flight controller."""
        self._download_files_for_step(selected_file, ask_confirmation, show_error)
        # Uploads validate each local file independently; incomplete downloads
        # must not prevent already available files from being uploaded.
        handle_upload_file(selected_file)

    def _download_files_for_step(
        self,
        selected_file: str,
        ask_confirmation: AskConfirmationCallback,
        show_error: ShowErrorCallback,
    ) -> None:
        """
        Handle file download workflow with injected GUI callbacks.

        This method implements the business logic for downloading files while
        allowing the GUI to handle user interactions through callbacks.

        Args:
            selected_file: The configuration file being processed.
            ask_confirmation: Callback to ask user if they want to download the file.
            show_error: Callback to show error messages to the user.

        """
        for url, local_filename in self._local_filesystem.get_download_files(selected_file):
            if self._local_filesystem.vehicle_configuration_file_exists(local_filename):
                continue  # Already present in the vehicle directory

            msg = _("Should the {local_filename} file be downloaded from the URL\n{url}?")
            if not ask_confirmation(_("Download file from URL"), msg.format(local_filename=local_filename, url=url)):
                logging_info(_("Download declined for %s"), local_filename)
                continue

            try:
                downloaded = download_file_from_url(url, local_filename)
            except OSError as error:
                logging_warning("Could not download %s to %s: %s", url, local_filename, error)
                downloaded = False
            if not downloaded:
                error_msg = _("Failed to download {local_filename} from {url}, please download it manually")
                show_error(_("Download failed"), error_msg.format(local_filename=local_filename, url=url))

    def should_upload_file_to_fc_workflow(  # pylint: disable=too-many-arguments
        self,
        selected_file: str,
        ask_confirmation: Callable[[str, str], bool],
        show_error: Callable[[str, str], None],
        show_warning: Callable[[str, str], None],
        get_progress_callback: Callable[[], Callable | None],
        *,
        run_upload: UploadExecutor | None = None,
    ) -> bool:
        """
        Handle file upload workflow with injected GUI callbacks.

        This method implements the business logic for uploading files to flight controller
        while allowing the GUI to handle user interactions through callbacks.

        Args:
            selected_file: The configuration file being processed.
            ask_confirmation: Callback to ask user if they want to upload the file.
            show_error: Callback to show error messages to the user.
            show_warning: Callback to show warning messages to the user.
            get_progress_callback: Factory callback that creates and returns a progress callback
                                   only when actually needed (after all checks pass).
            run_upload: Optional execution boundary for running transport work away from the UI thread.

        Returns:
            bool: True if upload was successful or not needed, False if upload failed.

        """
        files = self._local_filesystem.get_upload_files(selected_file)
        if not files:
            return True  # No upload required

        download_filenames = {
            download[1]
            for download in self._local_filesystem.get_download_files(selected_file)
            if isinstance(download, (tuple, list)) and len(download) == 2
        }

        def confirm_upload(local_filename: str, remote_filename: str) -> bool:
            message = _("Should the {local_filename} file be uploaded to the flight controller as {remote_filename}?")
            return ask_confirmation(
                _("Upload file to FC"),
                message.format(local_filename=local_filename, remote_filename=remote_filename),
            )

        outcomes = self._file_upload_workflow.upload_files(
            files, download_filenames, confirm_upload, get_progress_callback, run_upload=run_upload
        )
        return self._report_file_upload_outcomes(outcomes, show_error, show_warning)

    @staticmethod
    def _report_file_upload_outcomes(
        outcomes: list[FileUploadOutcome],
        show_error: ShowErrorCallback,
        show_warning: ShowWarningCallback,
    ) -> bool:
        """Present workflow outcomes and report whether all attempted uploads succeeded."""
        all_succeeded = True
        for outcome in outcomes:
            if outcome.disposition in (
                FileUploadDisposition.AWAITING_DOWNLOAD,
                FileUploadDisposition.ALREADY_CURRENT,
                FileUploadDisposition.USER_DECLINED,
                FileUploadDisposition.UPLOADED,
            ):
                continue
            if outcome.disposition is FileUploadDisposition.NO_CONNECTION:
                show_warning(_("Will not upload any file"), _("No flight controller connection"))
                return False
            if outcome.disposition is FileUploadDisposition.VERIFICATION_FAILED:
                show_warning(_("Upload failed"), _("Could not verify remote file %s") % outcome.remote_filename)
            elif outcome.disposition is FileUploadDisposition.LOCAL_FILE_MISSING:
                message = _("Local file {local_filename} does not exist").format(local_filename=outcome.local_filename)
                show_error(_("Upload failed"), message)
            elif outcome.disposition is FileUploadDisposition.EMPTY_LOCAL_FILE:
                message = _("Local file {local_filename} is empty; it cannot be uploaded").format(
                    local_filename=outcome.local_filename
                )
                show_error(_("Upload failed"), message)
            elif outcome.disposition is FileUploadDisposition.UPLOAD_FAILED:
                message = _("Failed to upload {local_filename} to {remote_filename}, please upload it manually").format(
                    local_filename=outcome.local_filename,
                    remote_filename=outcome.remote_filename,
                )
                show_error(_("Upload failed"), message)
            all_succeeded = False
        return all_succeeded

    def ensure_upload_preconditions(
        self,
        selected_params: dict[str, object],
        show_warning: ShowWarningCallback,
    ) -> bool:
        """Validate prerequisites before attempting to upload selected parameters."""
        if not selected_params:
            logging_warning(_("No parameter was selected for upload, will not upload any parameter"))
            show_warning(_("Will not upload any parameter"), _("No parameter was selected for upload"))
            return False

        if not self.fc_parameters:
            logging_warning(_("No parameters were yet downloaded from the flight controller, will not upload any parameter"))
            show_warning(_("Will not upload any parameter"), _("No flight controller connection"))
            return False

        return True

    def download_flight_controller_parameters(
        self,
        get_progress_callback: Callable[[], Callable | None] | None = None,
        persist_project_state: bool = True,
        *,
        response_timeout: float | None = None,
    ) -> tuple[dict, dict]:
        """
        Download parameters from the flight controller.

        Args:
            get_progress_callback: Optional factory function that creates and returns a progress callback.
            persist_project_state: Whether to update AMC-managed default-value data after the download.
            response_timeout: Optional maximum response wait in seconds for either download protocol.

        Returns:
            tuple: (fc_parameters, param_default_values) downloaded from the flight controller.

        """
        # Get progress callback from factory if provided
        progress_callback = get_progress_callback() if get_progress_callback else None

        # Download all parameters from the flight controller
        download_dir = self._parameter_download_dir or Path(self._local_filesystem.vehicle_dir)
        fc_parameters, param_default_values = self._flight_controller.download_params(
            progress_callback,
            download_dir / "complete.param",
            download_dir / "00_default.param",
            response_timeout=response_timeout,
        )

        # Note: fc_parameters are already updated internally in the flight controller
        # via params_manager.download_params()

        if fc_parameters:
            messages = self.reconcile_fc_parameter_snapshot(fc_parameters)
            if messages is not None:
                errors, infos = messages
                for title, message in errors:
                    logging_warning("%s: %s", title, message)
                for title, message in [*infos, *self.new_final_row_infos()]:
                    logging_info("%s: %s", title, message)

        # Write default values to file if available
        if persist_project_state and param_default_values:
            self._local_filesystem.write_param_default_values_to_file(param_default_values)

        return fc_parameters, param_default_values

    def upload_parameters_that_require_reset_workflow(  # pylint: disable=too-many-locals
        self,
        selected_params: dict,
        ask_confirmation: AskConfirmationCallback,
        show_error: ShowErrorCallback,
        progress_callback: Callable | None = None,
    ) -> tuple[bool, set[str], bool]:
        """
        Upload parameters that require reset to the flight controller.

        Args:
            selected_params: Dictionary of parameters to upload.
            ask_confirmation: Callback to ask user for confirmation.
            show_error: Callback to show error messages.
            progress_callback: Optional callback for reset and reconnect progress updates.
            selected_params: Upload payload used to calculate an external BRD_BOOT_DELAY.

        Returns:
            tuple[bool, set[str], bool]: Reset occurrence, names uploaded before reset, and workflow success.

        """
        reset_required = False
        uploaded_params = set()
        error_messages = []

        # Leave confirmed-absent parameters for the upload pass after reboot.
        # An uploaded script registers its parameters only after that reboot, so ask for a possible reset for them.
        absent_names = {
            name
            for name in selected_params
            if self.fc_parameters.get(name) is None and name in self._parameters_absent_from_firmware
        }
        reset_unsure_params = (
            [name for name in selected_params if name in absent_names] if self._step_uploads_lua_script() else []
        )
        writable_params = {name: param for name, param in selected_params.items() if name not in absent_names}
        # Write each selected parameter to the flight controller
        for param_name, param in writable_params.items():
            try:
                fc_value = self.fc_parameters.get(param_name)
                needs_upload = fc_value is None or not is_within_tolerance(fc_value, param.value)
                if needs_upload:
                    if self.parameter_requires_reboot(param_name):
                        success, error_msg = self._flight_controller.set_param(param_name, float(param.value))
                        if not success:
                            logging_error(_("Failed to set parameter %s: %s"), param_name, error_msg)
                            continue
                        uploaded_params.add(param_name)
                        if param_name in self._flight_controller.fc_parameters:
                            logging_info(
                                _("Parameter %s changed from %f to %f, reset required"),
                                param_name,
                                self._flight_controller.fc_parameters[param_name],
                                param.value,
                            )
                        else:
                            logging_info(_("Parameter %s changed to %f, reset required"), param_name, param.value)
                        reset_required = True
                    # Check if any of the selected parameters have a _TYPE, _EN, or _ENABLE suffix
                    # SID_AXIS only requires a possible reset when changing from 0 to a non-zero value
                    elif param_name.endswith(("_TYPE", *_ENABLE_PARAMETER_SUFFIXES)) or (
                        param_name == "SID_AXIS"
                        and math.isclose(
                            float(self._flight_controller.fc_parameters.get("SID_AXIS", 0.0)),
                            0.0,
                            abs_tol=1e-6,
                        )
                        and not math.isclose(float(param.value), 0.0, abs_tol=1e-6)
                    ):
                        success, error_msg = self._flight_controller.set_param(param_name, float(param.value))
                        if not success:
                            logging_error(_("Failed to set parameter %s: %s"), param_name, error_msg)
                            continue
                        uploaded_params.add(param_name)
                        if param_name in self._flight_controller.fc_parameters:
                            logging_info(
                                _("Parameter %s changed from %f to %f, possible reset required"),
                                param_name,
                                self._flight_controller.fc_parameters[param_name],
                                param.value,
                            )
                        else:
                            logging_info(_("Parameter %s changed to %f, possible reset required"), param_name, param.value)
                        reset_unsure_params.append(param_name)
            except ValueError as e:
                error_msg = _("Failed to set parameter {param_name}: {e}").format(param_name=param_name, e=e)
                logging_error(error_msg)
                error_messages.append(error_msg)
        # Handle any errors with GUI dialogs
        for error_msg in error_messages:
            show_error(_("ArduPilot methodic configurator"), error_msg)

        reset_succeeded = self.reset_and_reconnect_workflow(
            reset_required,
            reset_unsure_params,
            ask_confirmation,
            show_error,
            progress_callback,
            selected_params,
        )

        reset_happened = reset_required or bool(reset_unsure_params)
        return reset_happened, uploaded_params, reset_succeeded

    def _calculate_reset_time(self, selected_params: dict | None = None) -> int:
        """
        Calculate the extra sleep time needed for reset based on boot delay parameters.

        Returns:
            int: Extra sleep time in seconds.

        """
        if selected_params and "BRD_BOOT_DELAY" in selected_params:
            param_boot_delay = float(selected_params["BRD_BOOT_DELAY"].value)
        else:
            param_boot_delay = (
                self.current_step_parameters["BRD_BOOT_DELAY"].get_new_value()
                if "BRD_BOOT_DELAY" in self.current_step_parameters
                else 0.0
            )
        flightcontroller_boot_delay = self._flight_controller.fc_parameters.get("BRD_BOOT_DELAY", 0)
        return int(max(param_boot_delay, flightcontroller_boot_delay) // 1000 + 1)  # round up

    def _reset_and_reconnect_flight_controller(
        self,
        progress_callback: Callable | None = None,
        sleep_time: int | None = None,
        selected_params: dict | None = None,
    ) -> str | None:
        """
        Reset and reconnect to the flight controller.

        Args:
            progress_callback: Optional callback function for reset and reconnect progress updates.
            sleep_time: Optional sleep time override. If None, calculates based on boot delay parameters.
            selected_params: Upload payload used to calculate an external BRD_BOOT_DELAY.

        Returns:
            Optional[str]: Error message if reset failed, None if successful.

        """
        if sleep_time is None:
            sleep_time = self._calculate_reset_time(selected_params)

        return self._flight_controller.reset_and_reconnect(progress_callback, int(sleep_time))

    def reset_all_parameters_to_default(
        self,
        show_error: ShowErrorCallback,
        progress_callback: Callable | None = None,
        get_download_progress_callback: Callable[[], Callable | None] | None = None,
        *,
        persist_project_state: bool = True,
    ) -> bool:
        """Reset and reconnect the FC, optionally persisting downloaded project defaults."""
        success, error_message = self._flight_controller.reset_all_parameters_to_default_and_reconnect(
            progress_callback,
        )
        if not success:
            show_error(_("ArduPilot methodic configurator"), error_message)
            return False
        fc_parameters, _param_default_values = self.download_flight_controller_parameters(
            get_download_progress_callback, persist_project_state=persist_project_state
        )
        if not fc_parameters:
            show_error(
                _("ArduPilot methodic configurator"),
                _("Could not download parameters after resetting the flight controller."),
            )
            return False
        return True

    def reset_and_reconnect_workflow(  # pylint: disable=too-many-arguments, too-many-positional-arguments
        self,
        fc_reset_required: bool,
        fc_reset_unsure: list[str],
        ask_confirmation: AskConfirmationCallback,
        show_error: ShowErrorCallback,
        progress_callback: Callable | None = None,
        selected_params: dict | None = None,
    ) -> bool:
        """
        Complete workflow for resetting and reconnecting to flight controller with user interaction.

        This method orchestrates the complete reset process including:
        - Asking user confirmation for uncertain reset scenarios
        - Performing the actual reset and reconnection
        - Handling errors appropriately

        Args:
            fc_reset_required: Whether reset is definitively required
            fc_reset_unsure: List of parameters that potentially require reset
            ask_confirmation: Callback to ask user for confirmation
            show_error: Callback to show error messages
            progress_callback: Optional callback for reset and reconnect progress updates
            selected_params: Upload payload used to calculate an external BRD_BOOT_DELAY.

        Returns:
            bool: True if reset was performed (or not needed), False if reset failed

        """
        # Determine if reset is needed based on required flag and user confirmation for uncertain cases
        should_reset = fc_reset_required
        if not fc_reset_required and fc_reset_unsure:
            # Ask the user if they want to reset the ArduPilot
            param_list_str = ", ".join(fc_reset_unsure)
            msg = _("{param_list_str} parameter(s) potentially require a reset\nDo you want to reset the ArduPilot?")
            should_reset = ask_confirmation(_("Possible reset required"), msg.format(param_list_str=param_list_str))

        if should_reset:
            error_message = self._reset_and_reconnect_flight_controller(
                progress_callback,
                selected_params=selected_params,
            )
            if error_message:
                show_error(_("ArduPilot methodic configurator"), error_message)
                return False
            return True

        return True  # No reset needed

    def _upload_parameters_to_fc(  # pylint: disable=too-many-locals
        self,
        selected_params: dict,
        show_error: Callable[[str, str], None],
        progress_callback: Callable | None = None,
        *,
        update_tuning_report: bool = True,
    ) -> int:
        """
        Upload selected parameters to flight controller.

        Args:
            selected_params: Dictionary of parameters to upload.
            show_error: Callback to show error messages to the user.
            progress_callback: Optional callback for progress updates.
            update_tuning_report: Whether to update the AMC project tuning report.

        Returns:
            int: Number of changed parameters.

        """
        error_messages = []
        nr_changed = 0
        nr_unchanged = 0
        total_params = len(selected_params)

        for idx, (param_name, param) in enumerate(selected_params.items(), start=1):
            if progress_callback:
                progress_callback(idx, total_params)
            try:
                previous_value = self._flight_controller.fc_parameters.get(param_name)
                success, error_msg = self._flight_controller.set_param(param_name, param.value)
                if not success:
                    error_messages.append(
                        _("Failed to set parameter %(name)s: %(error)s") % {"name": param_name, "error": error_msg}
                    )
                    continue
                if previous_value is None or not is_within_tolerance(previous_value, param.value):
                    if previous_value is not None:
                        logging_info(
                            _("Parameter %s changed from %f to %f"),
                            param_name,
                            previous_value,
                            param.value,
                        )
                    else:
                        logging_info(
                            _("Parameter %s changed to %f"),
                            param_name,
                            param.value,
                        )
                    nr_changed += 1
                else:
                    logging_info(_("Parameter %s unchanged from %f"), param_name, param.value)
                    nr_unchanged += 1
            except ValueError as _e:
                error_msg = _("Failed to set parameter {param_name}: {_e}").format(**locals())
                logging_error(error_msg)
                error_messages.append(error_msg)

        # Handle any errors with GUI dialogs
        for error_msg in error_messages:
            show_error(_("ArduPilot methodic configurator"), error_msg)

        changed_msg = _("%d FC parameter(s) changed value") % nr_changed if nr_changed else ""
        unchanged_msg = (
            _("%d FC parameter(s) already had the value defined in this configuration step") % nr_unchanged
            if nr_unchanged
            else ""
        )
        msg = changed_msg + (", " if nr_changed and nr_unchanged else "") + unchanged_msg
        logging_info(msg)

        if update_tuning_report:
            self._update_tuning_report()
        return nr_changed

    def _update_tuning_report(self) -> None:
        acceleration_prefix = "ATC_ACCEL"
        with contextlib.suppress(InvalidVersion):
            version = str(self._local_filesystem.fw_version).split(" ", maxsplit=1)[0]
            if Version(version) >= Version("4.7.0"):
                acceleration_prefix = "ATC_ACC"
        report_params = [
            f"{acceleration_prefix}_P_MAX",
            f"{acceleration_prefix}_R_MAX",
            f"{acceleration_prefix}_Y_MAX",
            "ATC_ANG_PIT_P",
            "ATC_ANG_RLL_P",
            "ATC_ANG_YAW_P",
            "ATC_RAT_PIT_FLTD",
            "ATC_RAT_PIT_FLTE",
            "ATC_RAT_PIT_FLTT",
            "ATC_RAT_RLL_FLTD",
            "ATC_RAT_RLL_FLTE",
            "ATC_RAT_RLL_FLTT",
            "ATC_RAT_YAW_FLTD",
            "ATC_RAT_YAW_FLTE",
            "ATC_RAT_YAW_FLTT",
            "ATC_RAT_PIT_D",
            "ATC_RAT_PIT_I",
            "ATC_RAT_PIT_P",
            "ATC_RAT_RLL_D",
            "ATC_RAT_RLL_I",
            "ATC_RAT_RLL_P",
            "ATC_RAT_YAW_D",
            "ATC_RAT_YAW_I",
            "ATC_RAT_YAW_P",
            "INS_ACCEL_FILTER",
            "INS_GYRO_FILTER",
        ]
        uses_v2_steps = self._local_filesystem.vehicle_type in {"ArduCopter", "ArduPlane", "Rover"}
        report_files = [
            "00_default.param",
            "17_initial_atc.param" if self._local_filesystem.vehicle_type == "Rover" else "13_initial_atc.param",
            *[
                current if uses_v2_steps else legacy
                for legacy, current in (
                    ("23_optional_pid_adjustment.param", "27_optional_pid_adjustment.param"),
                    ("30_quick_tune_results.param", "34_quick_tune_results.param"),
                    ("36_autotune_roll_results.param", "40_autotune_roll_results.param"),
                    ("38_autotune_pitch_results.param", "42_autotune_pitch_results.param"),
                    ("40_autotune_yaw_results.param", "44_autotune_yaw_results.param"),
                    ("42_autotune_yawd_results.param", "46_autotune_yawd_results.param"),
                    ("44_autotune_roll_pitch_retune_results.param", "48_autotune_roll_pitch_retune_results.param"),
                )
            ],
        ]
        if self._local_filesystem.vehicle_type == "Heli":
            report_params.extend(["ATC_RAT_PIT_FF", "ATC_RAT_RLL_FF", "ATC_RAT_YAW_FF"])
            report_files = [
                "00_default.param",
                "24_initial_atc.param",
                "40_optional_pid_adjustment.param",
                "43_autotune_roll_pitch_ff_results.param",
                "47_autotune_pitch_rate_pd_results.param",
                "51_autotune_roll_rate_pd_results.param",
                "54_quick_tune_results.param",
                "55_autotune_roll_pitch_angle_p_results.param",
                "63_autotune_yaw_angle_p_results.param",
                "64_autotune_roll_results.param",
                "66_autotune_pitch_results.param",
                "68_autotune_yaw_results.param",
                "70_autotune_yawd_results.param",
                "72_autotune_roll_pitch_retune_results.param",
            ]

        report_file_path = Path(getattr(self._local_filesystem, "vehicle_dir", ".")) / "tuning_report.csv"

        # Write a CSV with a header ("param", <list of files>) and one row per parameter.
        with open(report_file_path, "w", newline="\n", encoding="utf-8") as file:
            writer = csv_writer(file)
            writer.writerow(["param", *report_files])

            for param_name in report_params:
                row = [param_name]
                for param_file in report_files:
                    try:
                        if param_file == "00_default.param":
                            value = str(self._local_filesystem.param_default_dict[param_name].value)
                        else:
                            value = str(self._local_filesystem.file_parameters[param_file][param_name].value)
                    except (KeyError, ValueError):
                        # On any unexpected structure, leave the value empty (don't crash)
                        value = ""
                    row.append(value)
                writer.writerow(row)

    def upload_selected_params_workflow(  # pylint: disable=too-many-arguments, too-many-positional-arguments, too-many-locals
        self,
        selected_params: dict,
        ask_confirmation: AskConfirmationCallback,
        ask_retry_cancel: AskRetryCancelCallback,
        show_error: ShowErrorCallback,
        get_upload_progress_callback: Callable[[], Callable | None] | None = None,
        get_connection_progress_callback: Callable[[], Callable | None] | None = None,
        get_download_progress_callback: Callable[[], Callable | None] | None = None,
        *,
        persist_project_state: bool = True,
    ) -> bool:
        """
        Complete workflow for uploading selected parameters, including reset, upload, validation, and retry.

        Args:
            selected_params: Dictionary of parameters to upload.
            ask_confirmation: Callback to ask user for confirmation.
            ask_retry_cancel: Callback to ask user to retry or cancel on upload error.
            show_error: Callback to show error messages.
            get_upload_progress_callback: Optional factory function that creates and returns an upload progress callback.
            get_connection_progress_callback: Optional factory function that creates and returns a reset/reconnect progress
                                              callback.
            get_download_progress_callback: Optional factory function that creates and returns a download progress callback.
            persist_project_state: Whether to write AMC step state, tuning reports, and FC-difference exports.

        Returns:
            True only when the upload and post-upload validation complete successfully.

        """
        should_retry = True
        while should_retry:
            should_retry = False

            logging_info(
                _("Uploading %d selected %s parameters to flight controller..."),
                len(selected_params),
                self.current_file,
            )
            # Include the complete upload/reset/verification workflow, while
            # using a monotonic high-resolution clock for elapsed time.
            upload_start_time = perf_counter()

            # Get progress callbacks from factories if provided
            progress_callback_for_upload = get_upload_progress_callback() if get_upload_progress_callback else None
            progress_callback_for_connection = get_connection_progress_callback() if get_connection_progress_callback else None
            progress_callback_for_download = get_download_progress_callback() if get_download_progress_callback else None
            # Upload parameters that require reset
            reset_happened, already_uploaded_params, reset_succeeded = self.upload_parameters_that_require_reset_workflow(
                selected_params, ask_confirmation, show_error, progress_callback_for_connection
            )
            if not reset_succeeded:
                self._at_least_one_changed = False
                return False

            # If reset happened, fc_parameters cache was cleared during disconnect/reconnect
            # Re-download parameters now so _upload_parameters_to_fc has valid cache for comparison
            if reset_happened:
                fc_parameters, _param_default_values = self.download_flight_controller_parameters(
                    _create_progress_callback_factory(progress_callback_for_download),
                    persist_project_state=persist_project_state,
                )
                if not fc_parameters:
                    show_error(
                        _("ArduPilot methodic configurator"),
                        _("Could not download parameters after resetting the flight controller. Upload was stopped."),
                    )
                    self._at_least_one_changed = False
                    return False

            # Upload remaining parameters (excluding those already uploaded in reset workflow)
            remaining_params = {k: v for k, v in selected_params.items() if k not in already_uploaded_params}
            nr_changed = self._upload_parameters_to_fc(
                remaining_params,
                show_error,
                progress_callback_for_upload,
                update_tuning_report=persist_project_state,
            )

            # Add count of already uploaded params to total changed count
            nr_changed += len(already_uploaded_params)

            if reset_happened or nr_changed > 0:
                self._at_least_one_changed = True

            if selected_params:
                # Re-download all parameters to validate
                # Note: Passing the callback directly, not the factory, since we already got it
                fc_parameters, _param_default_values = self.download_flight_controller_parameters(
                    _create_progress_callback_factory(progress_callback_for_download),
                    persist_project_state=persist_project_state,
                )
                upload_error = ""
                if not fc_parameters:
                    upload_error = _("Could not download parameters after upload. The upload could not be verified.")
                elif failed_params := self._validate_uploaded_parameters(selected_params, fc_parameters):
                    upload_error = _("Failed to upload the following parameters to the flight controller:\n") + ", ".join(
                        failed_params
                    )

                if upload_error:
                    should_retry = ask_retry_cancel(_("Parameter upload error"), upload_error)
                    if should_retry:
                        continue
                    self._at_least_one_changed = False
                    return False
                logging_info(
                    _("Uploaded and verified %(parameter_count)d parameters in %(duration_ms)d ms"),
                    {
                        "parameter_count": len(selected_params),
                        "duration_ms": int((perf_counter() - upload_start_time) * 1000),
                    },
                )
                logging_info(_("All parameters uploaded to the flight controller successfully"))

                if persist_project_state and self._should_export_fc_params_diff:
                    self._export_fc_params_missing_or_different()

        if persist_project_state:
            self._write_current_file()
        self._at_least_one_changed = False
        return True

    def upload_external_params_workflow(  # pylint: disable=too-many-arguments,too-many-positional-arguments
        self,
        selected_params: dict,
        ask_confirmation: AskConfirmationCallback,
        ask_retry_cancel: AskRetryCancelCallback,
        show_error: ShowErrorCallback,
        get_upload_progress_callback: Callable[[], Callable | None] | None = None,
        get_connection_progress_callback: Callable[[], Callable | None] | None = None,
        get_download_progress_callback: Callable[[], Callable | None] | None = None,
    ) -> bool:
        """Upload external parameters without changing AMC project bookkeeping or reports."""
        return self.upload_selected_params_workflow(
            selected_params,
            ask_confirmation,
            ask_retry_cancel,
            show_error,
            get_upload_progress_callback,
            get_connection_progress_callback,
            get_download_progress_callback,
            persist_project_state=False,
        )

    @staticmethod
    def _validate_uploaded_parameters(selected_params: dict, fc_parameters: dict[str, float]) -> list[str]:
        logging_info(_("Re-downloaded all parameters from the flight controller"))

        # Validate that the read parameters are the same as the ones in the current_file
        param_upload_error = []
        for param_name, param in selected_params.items():
            if param is None:
                continue
            fc_value = fc_parameters.get(param_name)
            if fc_value is None:
                logging_error(
                    _("Parameter %s upload to the flight controller failed. Expected: %f, Actual: N/A"),
                    param_name,
                    param.value,
                )
            elif not is_within_tolerance(fc_value, float(param.value)):
                logging_error(
                    _("Parameter %s upload to the flight controller failed. Expected: %f, Actual: %f"),
                    param_name,
                    param.value,
                    fc_value,
                )
            else:
                continue
            param_upload_error.append(param_name)
        return param_upload_error

    def _get_non_default_non_read_only_fc_params(self) -> ParDict:
        """
        Get flight controller parameters that are not default values and not read-only.

        Returns:
            ParDict: Dictionary of parameters that are writable and have non-default values.

        """
        # Create FC parameters dictionary
        fc_parameters = ParDict.from_fc_parameters(self._flight_controller.fc_parameters)

        # Early exit if no FC parameters available
        if len(fc_parameters) == 0:
            return fc_parameters

        nondefault = self._fc_parameters_missing_or_different(fc_parameters, self._local_filesystem.param_default_dict)
        return ParDict(
            {name: par for name, par in nondefault.items() if not self.get_parameter_metadata(name).get("ReadOnly")}
        )

    def _fc_parameters_missing_or_different(self, fc_parameters: ParDict, project: ParDict) -> ParDict:
        """Compare bitmasks exactly while allowing floating-point tolerance for continuous parameters."""
        return ParDict(
            {
                name: par
                for name, par in fc_parameters.items()
                if name not in project
                or not (
                    par.value == project[name].value
                    if "Bitmask" in self.get_parameter_metadata(name)
                    else is_within_tolerance(par.value, project[name].value)
                )
            }
        )

    def _export_fc_params_missing_or_different_in_amc_files(self, fc_parameters: ParDict, last_filename: str) -> str | None:
        """
        Export flight controller parameters that are missing or different in AMC parameter files.

        This function creates a compound state of all parameters from AMC files (excluding defaults),
        compares them with FC parameters, and exports any parameters that are either missing from
        AMC files or have different values to a separate parameter file.

        Args:
            fc_parameters: Flight controller parameters to compare against.
            last_filename: Last configuration file to process (inclusive).

        Returns:
            The name of the exported file, or None if nothing was exported.

        """
        if not self._flight_controller.fc_parameters:
            return None

        params_missing_in_the_amc_param_files, first_config_step_filename = self.compute_missing_or_different(
            fc_parameters, last_filename
        )

        # Export to file if there are any missing/different parameters
        if params_missing_in_the_amc_param_files:
            # Generate filename based on the range of processed files
            first_name_without_ext = first_config_step_filename.rsplit(".", 1)[0] if first_config_step_filename else "unknown"
            # the last filename already has the .param extension
            filename = f"fc_params_missing_or_different_in_the_amc_param_files_{first_name_without_ext}_to_{last_filename}"
            self._local_filesystem.export_to_param(params_missing_in_the_amc_param_files, filename, annotate_doc=False)
            logging_info(
                _("Exported %d FC parameters missing or different in AMC files to %s"),
                len(params_missing_in_the_amc_param_files),
                filename,
            )
            return filename
        logging_info(_("No FC parameters are missing or different from AMC parameter files"))
        return None

    def compute_missing_or_different(self, fc_parameters: ParDict, last_filename: str) -> tuple[ParDict, str | None]:
        # Create the compounded state of all parameters stored in the AMC .param files
        compound, first_config_step_filename = self._local_filesystem.compound_params(last_filename=last_filename)

        # Calculate parameters that only exist in fc_parameters or have a different value from compound
        params_missing_in_the_amc_param_files = self._fc_parameters_missing_or_different(fc_parameters, compound)

        boot_calibration_params_to_remove = [
            "COMPASS_DEC",
            "INS_ACC1_CALTEMP",
            "INS_ACC2_CALTEMP",
            "INS_ACC2OFFS_X",
            "INS_ACC2OFFS_Y",
            "INS_ACC2OFFS_Z",
            "INS_ACC3SCAL_X",
            "INS_ACC3SCAL_Y",
            "INS_ACC3SCAL_Z",
            "INS_ACCOFFS_X",
            "INS_ACCOFFS_Y",
            "INS_ACCOFFS_Z",
            "INS_GYR1_CALTEMP",
            "INS_GYR2_CALTEMP",
            "INS_GYR3_CALTEMP",
            "INS_GYR2OFFS_X",
            "INS_GYR2OFFS_Y",
            "INS_GYR2OFFS_Z",
            "INS_GYR3OFFS_X",
            "INS_GYR3OFFS_Y",
            "INS_GYR3OFFS_Z",
            "INS_GYROFFS_X",
            "INS_GYROFFS_Y",
            "INS_GYROFFS_Z",
        ]
        for param_name in boot_calibration_params_to_remove:
            if param_name in params_missing_in_the_amc_param_files:
                del params_missing_in_the_amc_param_files[param_name]

        return params_missing_in_the_amc_param_files, first_config_step_filename

    def missing_project_parameter_names(self) -> list[str]:
        files = self.parameter_files()
        if not files or not self.fc_parameters:
            return []
        differences, _first = self.compute_missing_or_different(self._get_non_default_non_read_only_fc_params(), files[-1])
        return list(differences)

    def component_edit_snapshot(self) -> ComponentDataModel:
        schema = VehicleComponentsJsonSchema(self._local_filesystem.load_schema())
        snapshot = ComponentDataModel(
            self._local_filesystem.vehicle_components_fs.data or {}, schema.get_all_value_datatypes(), schema
        )
        snapshot.init_battery_chemistry()
        snapshot.init_possible_choices(self._local_filesystem.doc_dict)
        return snapshot

    def is_current_parameter_dirty(self, parameter: ArduPilotParameter) -> bool:
        """Include unsaved additions even when the initial controller value is unchanged."""
        return parameter.is_dirty or (
            parameter.name in self._added_parameters and self.current_step_parameters.get(parameter.name) is parameter
        )

    def is_parameter_explicitly_added(self, name: str) -> bool:
        """Return whether the user added or re-added this row in the current step."""
        return self._staged_edits.is_added(name)

    def parameter_requires_reboot(self, name: str) -> bool:
        """Check the firmware documentation and known boot-only parameters."""
        return parameter_requires_reboot(name, self._local_filesystem.doc_dict)

    def has_unsaved_component_changes(self) -> bool:
        return self._has_component_unsaved_changes()

    def get_parameter_provenance(self, name: str) -> dict[str, Any]:
        rows = []
        upto = None
        rules = []
        files = self.parameter_files()
        for index, step in enumerate(files):
            definition = self._local_filesystem.configuration_steps.get(step, {})
            forced = name in definition.get("forced_parameters", {})
            derived = name in definition.get("derived_parameters", {})
            if (
                forced
                or derived
                or any(name in definition.get(k, {}) for k in ("add_parameters", "delete_parameters", "rename_connection"))
            ):
                rules.append(step)
            par = self._local_filesystem.file_parameters[step].get(name)
            if par is not None:
                reason = parameter_without_serial_metadata(name, par).comment or ""
                override = (forced or derived) and reason.startswith(MANUAL_OVERRIDE_PREFIX)
                rows.append(
                    {
                        "step": step,
                        "value": par.value,
                        "change_reason": reason.removeprefix(MANUAL_OVERRIDE_PREFIX).lstrip(" ") if override else reason,
                        "manual_override": override,
                        "is_current_step": step == self.current_file,
                        "forced": forced,
                        "derived": derived,
                    }
                )
                if self.current_file in files and index <= files.index(self.current_file):
                    upto = par.value
        p = self.current_step_parameters.get(name)
        return {
            "name": name,
            "set_in_steps": rows,
            "effective_project_value": rows[-1]["value"] if rows else None,
            "effective_value_up_to_current_step": upto,
            "current_step_new_value": p.get_new_value() if p else None,
            "fc_value": self.fc_parameters.get(name),
            "default_value": self.get_parameter_default(name),
            "steps_with_forced_or_derived_rule": rules,
        }

    @property
    def has_fc_parameters(self) -> bool:
        """Return True if the flight controller parameters are available for comparison."""
        return bool(self._flight_controller.fc_parameters)

    def export_fc_params_missing_or_different_up_to_current_step(self) -> str | None:
        """
        Export the FC parameters that are missing or different in the AMC files up to the current step.

        Returns:
            The name of the exported file, or None if nothing was exported.

        """
        return self._export_fc_params_missing_or_different_in_amc_files(
            self._get_non_default_non_read_only_fc_params(), self.current_file
        )

    def _export_fc_params_missing_or_different(self) -> None:
        non_default_non_read_only_fc_params = self._get_non_default_non_read_only_fc_params()

        last_config_step_filename = list(self._local_filesystem.file_parameters.keys())[-1]
        # Export FC parameters that are missing or different from AMC parameter files
        self._export_fc_params_missing_or_different_in_amc_files(non_default_non_read_only_fc_params, self.current_file)
        self._export_fc_params_missing_or_different_in_amc_files(
            non_default_non_read_only_fc_params, last_config_step_filename
        )

    def get_remote_files(
        self,
        remote_directory: str = "/APM/LOGS/",
    ) -> list[FlightControllerLogFile] | None:
        """Return files and directories in the selected remote directory."""
        return self._flight_controller.list_remote_files(remote_directory)

    def download_last_flight_log(
        self,
        local_filename: str,
        progress_callback: Callable[[int, int], None] | None = None,
    ) -> LastLogDownloadResult:
        """Download the last log while preserving its specific outcome."""
        return self._flight_controller.download_last_flight_log(local_filename, progress_callback)

    def upload_file_to_fc(
        self,
        local_filename: str,
        remote_filename: str,
        progress_callback: Callable[[int, int], None] | None = None,
    ) -> bool:
        """Upload one local file to the flight controller."""
        return self._flight_controller.upload_file(local_filename, remote_filename, progress_callback)

    def download_remote_file(
        self,
        remote_path: str,
        local_filename: str,
        progress_callback: Callable[[int, int], None] | None = None,
    ) -> bool:
        """Download one explicitly selected remote file."""
        return self._flight_controller.download_remote_file(remote_path, local_filename, progress_callback)

    def verify_remote_file(self, remote_path: str, local_filename: str) -> bool | None:
        """Compare a transferred local file with the remote file CRC."""
        return self._flight_controller.verify_remote_file(remote_path, local_filename)

    def make_remote_directory(self, remote_directory: str) -> bool:
        """Create one remote directory."""
        return self._flight_controller.make_remote_directory(remote_directory)

    def delete_remote_path(self, remote_path: str, is_directory: bool = False) -> bool:
        """Delete one remote file or directory."""
        return self._flight_controller.delete_remote_path(remote_path, is_directory)

    def rename_remote_path(self, remote_path: str, new_remote_path: str) -> bool:
        """Rename one remote file or directory."""
        return self._flight_controller.rename_remote_path(remote_path, new_remote_path)

    def is_configuration_step_optional(self, file_name: str | None = None, threshold_pct: int = 20) -> bool:
        """
        Check if the configuration step for the given file is optional.

        Args:
            file_name: Name of the configuration file to check, defaults to self.current_file.
            threshold_pct: Threshold percentage below which the step is considered optional.

        Returns:
            bool: True if the configuration step is optional, False if mandatory.

        """
        if file_name is None:
            file_name = self.current_file

        # Check if the configuration step for the given file is optional
        mandatory_text, _mandatory_url = self._local_filesystem.get_documentation_text_and_url(file_name, "mandatory")
        # Extract percentage from mandatory_text like "80% mandatory (20% optional)"
        percentage = 0
        if mandatory_text:
            try:
                percentage = int(mandatory_text.split("%")[0])
            except (ValueError, IndexError):
                percentage = 0

        return percentage <= threshold_pct

    def _get_adjacent_non_optional_file(self, current_file: str | None, gui_complexity: str, direction: int) -> str | None:
        """Find the nearest non-optional file in the requested direction."""
        files = list(self._local_filesystem.file_parameters.keys())
        if not files:
            return None

        if current_file is None:
            current_file = self.current_file

        try:
            file_index = files.index(current_file) + direction
        except ValueError:
            return None

        while 0 <= file_index < len(files):
            candidate_file = files[file_index]
            if not self.is_configuration_step_optional(candidate_file, threshold_pct=20 if gui_complexity == "simple" else -1):
                return candidate_file
            file_index += direction

        return None

    def get_next_non_optional_file(self, current_file: str | None = None, gui_complexity: str = "simple") -> str | None:
        """
        Get the next non-optional configuration file in sequence.

        Args:
            current_file: The current parameter file being processed, defaults to self.current_file.
            gui_complexity: The GUI complexity setting ("simple" or other).

        Returns:
            str | None: Next non-optional file name, or None if at the end.

        """
        continuation = self._step_shortcuts.continuation_after(current_file or self.current_file)
        if continuation is not None:
            return continuation
        return self._get_adjacent_non_optional_file(current_file, gui_complexity, direction=1)

    def get_previous_non_optional_file(self, current_file: str | None = None, gui_complexity: str = "simple") -> str | None:
        """
        Get the previous non-optional configuration file in sequence.

        Args:
            current_file: The current parameter file being processed, defaults to self.current_file.
            gui_complexity: The GUI complexity setting ("simple" or other).

        Returns:
            str | None: Previous non-optional file name, or None if at the beginning.

        """
        return self._get_adjacent_non_optional_file(current_file, gui_complexity, direction=-1)

    def _generate_parameter_summary(self) -> dict[str, ParDict]:
        """
        Generate categorized parameter summaries for the end of configuration workflow.

        Returns:
            dict: Dictionary with parameter categories and their ParDict objects.
                Keys: "complete", "read_only", "calibrations", "ids", "non_calibrations_non_ids"

        """
        # Get annotated FC parameters
        annotated_fc_parameters = self._local_filesystem.annotate_intermediate_comments_to_param_dict(
            self._flight_controller.fc_parameters
        )
        if not annotated_fc_parameters:
            return {}

        # Categorize parameters using filesystem logic
        categorized = self._local_filesystem.categorize_parameters(annotated_fc_parameters)
        try:
            (
                non_default__read_only_params,
                non_default__writable_calibrations,
                non_default__ids,
                non_default__writable_non_calibrations_non_ids,
            ) = categorized
        except (TypeError, ValueError):
            # Keep summary generation resilient if categorization returns an invalid result at runtime.
            return {}

        return {
            "complete": annotated_fc_parameters,
            "read_only": non_default__read_only_params,
            "calibrations": non_default__writable_calibrations,
            "ids": non_default__ids,
            "non_calibrations_non_ids": non_default__writable_non_calibrations_non_ids,
        }

    def _get_parameter_summary_msg(self, parameter_summary: dict[str, ParDict]) -> str:
        """
        Get formatted parameter summary message for end-of-configuration display.

        Args:
            parameter_summary: Dictionary with parameter categories from generate_parameter_summary().

        Returns:
            str: Formatted message summarizing parameter categorization and counts.

        """
        if not parameter_summary:
            return _("No parameters available for summary.")

        # Calculate statistics
        nr_total_params = len(parameter_summary.get("complete", {}))
        nr_non_default__read_only_params = len(parameter_summary.get("read_only", {}))
        nr_non_default__writable_calibrations = len(parameter_summary.get("calibrations", {}))
        nr_non_default__ids = len(parameter_summary.get("ids", {}))
        nr_non_default__writable_non_calibrations_non_ids = len(parameter_summary.get("non_calibrations_non_ids", {}))
        nr_unchanged_params = (
            nr_total_params
            - nr_non_default__read_only_params
            - nr_non_default__writable_calibrations
            - nr_non_default__ids
            - nr_non_default__writable_non_calibrations_non_ids
        )

        # Format the summary message
        summary_message = _(
            "Methodic configuration of {nr_total_params} parameters complete:\n\n"
            "{nr_unchanged_params} kept their default value\n\n"
            "{nr_non_default__read_only_params} non-default read-only parameters - "
            "ignore these, you can not change them\n\n"
            "{nr_non_default__writable_calibrations} non-default writable sensor-calibrations - "
            "non-reusable between vehicles\n\n"
            "{nr_non_default__ids} non-default ID parameters - "
            "vehicle-instance dependent non-reusable values; review before reuse\n\n"
            "{nr_non_default__writable_non_calibrations_non_ids} non-default writable non-sensor-calibrations non-IDs - "
            "these can be reused between similar vehicles"
        )

        return summary_message.format(
            nr_total_params=nr_total_params,
            nr_unchanged_params=nr_unchanged_params,
            nr_non_default__read_only_params=nr_non_default__read_only_params,
            nr_non_default__writable_calibrations=nr_non_default__writable_calibrations,
            nr_non_default__ids=nr_non_default__ids,
            nr_non_default__writable_non_calibrations_non_ids=nr_non_default__writable_non_calibrations_non_ids,
        )

    def write_summary_files_workflow(  # pylint: disable=too-many-locals
        self,
        show_info: ShowInfoCallback,
        ask_confirmation: AskConfirmationCallback,
    ) -> bool:
        """
        Complete summary file writing workflow with user interaction via callbacks.

        This method orchestrates the entire summary file writing process, including:
        - Generating parameter summaries
        - Displaying summary information to user
        - Writing individual summary files with user confirmation
        - Creating zip file with user confirmation

        Args:
            show_info: Callback function for showing information messages.
            ask_confirmation: Callback function for asking user confirmation.

        Returns:
            bool: True if workflow completed successfully, False if no parameters available.

        """
        # Check if we have flight controller parameters
        if not self.fc_parameters:
            return False

        # Generate parameter summary using business logic
        parameter_summary = self._generate_parameter_summary()
        summary_message = self._get_parameter_summary_msg(parameter_summary)

        # Display summary information to user
        show_info(_("Last parameter file processed"), summary_message)

        # Extract categorized parameters
        complete_params = parameter_summary["complete"]
        read_only_params = parameter_summary["read_only"]
        calibration_params = parameter_summary["calibrations"]
        id_params = parameter_summary["ids"]
        non_calibration_non_ids_params = parameter_summary["non_calibrations_non_ids"]
        keys_to_remove = set(read_only_params) | set(calibration_params) | set(id_params)
        reusable = ParDict({k: v for k, v in complete_params.items() if k not in keys_to_remove})

        # Write individual summary files
        wrote_complete = self._write_single_summary_file_workflow(
            complete_params, "complete.param", annotate_doc=False, ask_confirmation=ask_confirmation
        )
        wrote_read_only = self._write_single_summary_file_workflow(
            read_only_params, "non-default_read-only.param", annotate_doc=False, ask_confirmation=ask_confirmation
        )
        wrote_calibrations = self._write_single_summary_file_workflow(
            calibration_params,
            "non-default_writable_calibrations.param",
            annotate_doc=False,
            ask_confirmation=ask_confirmation,
        )
        wrote_ids = self._write_single_summary_file_workflow(
            id_params,
            "non-default_writable_ids.param",
            annotate_doc=False,
            ask_confirmation=ask_confirmation,
        )
        wrote_non_calibrations_non_ids = self._write_single_summary_file_workflow(
            non_calibration_non_ids_params,
            "non-default_writable_non-calibrations_non-ids.param",
            annotate_doc=False,
            ask_confirmation=ask_confirmation,
        )
        wrote_reusable = self._write_single_summary_file_workflow(
            reusable,
            "reusable.param",
            annotate_doc=False,
            ask_confirmation=ask_confirmation,
        )

        # Create list of files for zipping
        files_to_zip = [
            (wrote_complete, "complete.param"),
            (wrote_read_only, "non-default_read-only.param"),
            (wrote_calibrations, "non-default_writable_calibrations.param"),
            (wrote_ids, "non-default_writable_ids.param"),
            (wrote_non_calibrations_non_ids, "non-default_writable_non-calibrations_non-ids.param"),
            (wrote_reusable, "reusable.param"),
        ]

        # Write zip file with user confirmation
        self._write_zip_file_workflow(files_to_zip, show_info, ask_confirmation)

        return True

    def _write_single_summary_file_workflow(
        self,
        param_dict: ParDict,
        filename: str,
        annotate_doc: bool,
        ask_confirmation: AskConfirmationCallback,
    ) -> bool:
        """
        Write a single summary file with user confirmation workflow.

        Args:
            param_dict: Parameter dictionary to write.
            filename: Target filename.
            annotate_doc: Whether to annotate with documentation.
            ask_confirmation: Callback function for asking user confirmation.

        Returns:
            bool: True if file was written, False otherwise.

        """
        # Check if we should write the file
        should_write_file = True  # Default to writing new files

        if not param_dict:
            return False

        # If file exists, ask user for confirmation
        if self._local_filesystem.vehicle_configuration_file_exists(filename):
            msg = _("{} file already exists.\nDo you want to overwrite it?")
            should_write_file = ask_confirmation(_("Overwrite existing file"), msg.format(filename))

        # Write the file using if confirmed and has parameters
        if should_write_file:
            self._local_filesystem.export_to_param(param_dict, filename, annotate_doc)
            logging_info(_("Summary file %s written"), filename)

        return should_write_file

    def _write_zip_file_workflow(
        self,
        files_to_zip: list[tuple[bool, str]],
        show_info: ShowInfoCallback,
        ask_confirmation: AskConfirmationCallback,
    ) -> bool:
        """
        Write zip file with user confirmation workflow.

        Args:
            files_to_zip: List of (should_include, filename) tuples.
            show_info: Callback function for showing information messages.
            ask_confirmation: Callback function for asking user confirmation.

        Returns:
            bool: True if file was written, False otherwise.

        """
        # Check if we should write the zip file
        should_write_file = True  # Default to writing new files

        # If file exists, ask user for confirmation
        if self._local_filesystem.zip_file_exists():
            zip_file_path = self._local_filesystem.zip_file_path()
            msg = _("{} file already exists.\nDo you want to overwrite it?")
            should_write_file = ask_confirmation(_("Overwrite existing file"), msg.format(zip_file_path))

        if should_write_file:
            self._local_filesystem.zip_files(files_to_zip)
            zip_file_path = self._local_filesystem.zip_file_path()
            msg = _(
                "All relevant files have been zipped into the \n"
                "{zip_file_path} file.\n\nYou can now upload this file to the ArduPilot Methodic\n"
                "Configuration Blog post on discuss.ardupilot.org."
            )
            show_info(_("Parameter files zipped"), msg.format(zip_file_path=zip_file_path))

        return should_write_file

    @staticmethod
    def _open_file_explorer_and_select(file_path: Path) -> None:
        """
        Open file explorer and select/highlight the specified file.

        This method opens the system's file manager and attempts to highlight the specified file.
        Behavior is OS-specific:
        - Windows: Uses explorer.exe with /select flag
        - macOS: Uses open command with -R flag
        - Linux: Attempts various file managers, falls back to opening parent directory

        Args:
            file_path: Path to the file to select in the file explorer.

        """
        try:
            system = platform.system()
            file_path_str = str(file_path.resolve())

            if system == "Windows":
                # Windows: explorer.exe /select,"path\to\file"
                subprocess.run(["explorer", "/select,", file_path_str], check=False)  # noqa: S603, S607
            elif system == "Darwin":
                # macOS: open -R /path/to/file
                subprocess.run(["open", "-R", file_path_str], check=False)  # noqa: S603, S607
            else:
                # Linux: Try various file managers in order of preference
                # Most support --select or similar flags for highlighting
                file_managers = [
                    ["nautilus", "--select", file_path_str],  # GNOME
                    ["dolphin", "--select", file_path_str],  # KDE
                    ["nemo", file_path_str],  # Cinnamon
                    ["thunar", file_path_str],  # XFCE
                ]

                opened = False
                for fm_cmd in file_managers:
                    try:
                        subprocess.run(fm_cmd, check=False)  # noqa: S603
                        opened = True
                        break
                    except FileNotFoundError:
                        continue

                # Fallback: just open the parent directory with xdg-open
                if not opened:
                    try:
                        subprocess.run(["xdg-open", str(file_path.parent)], check=False)  # noqa: S603, S607
                    except FileNotFoundError:
                        logging_warning("Could not open file explorer - no suitable file manager found")

        except (subprocess.SubprocessError, OSError) as e:
            logging_warning("Failed to open file explorer: %s", e)

    def create_forum_help_zip_workflow(
        self,
        show_info: ShowInfoCallback,
        show_error: ShowErrorCallback,
    ) -> bool:
        """
        Complete workflow for creating forum help zip file (< 100 KiB) with user interaction.

        This method orchestrates the complete forum help zip creation process including:
        - Creating the zip file with relevant files and small enough for forum upload
        - Opening file explorer with the zip file selected/highlighted
        - Displaying notification with file location and instructions
        - Opening the ArduPilot forum in browser

        Args:
            show_info: Callback to show information messages to the user.
            show_error: Callback to show error messages to the user.

        Returns:
            bool: True if workflow completed successfully, False if an error occurred.

        """
        try:
            vehicle_dir = Path(self._local_filesystem.vehicle_dir)

            # Verify at least one intermediate parameter file exists in file_parameters
            if not self._local_filesystem.file_parameters:
                msg = f"No intermediate parameter files found in {vehicle_dir}"
                raise FileNotFoundError(msg)

            # Generate zip filename with UTC timestamp
            now_utc = datetime.now(UTC)
            timestamp = now_utc.strftime("%Y%m%d_%H%M%S")
            vehicle_name = vehicle_dir.name
            zip_filename = f"{vehicle_name}_{timestamp}UTC.zip"

            # Build list of additional files to include (beyond what zip_files automatically includes)
            # The zip_files method already includes all files from file_parameters and common files
            # like vehicle.jpg, vehicle_components.json, last_uploaded_filename.txt, tempcal files, etc.
            # We just need to specify any extra files as empty list since zip_files handles them
            files_to_zip: list[tuple[bool, str]] = []

            # Use the filesystem's zip_files method with custom filename and without apm.pdef.xml
            # apm.pdef.xml is excluded to keep the zip file size small for forum upload
            # zip_files returns the full path to the created zip file
            zip_path = self._local_filesystem.zip_files(files_to_zip, zip_file_name=zip_filename, include_apm_pdef=False)

            logging_info("Created forum help zip file: %s", zip_path)

            # Open file explorer and select the created zip file
            self._open_file_explorer_and_select(Path(zip_path))

            webbrowser_open_url("https://discuss.ardupilot.org")

            # Show success notification to user
            show_info(
                _("Zip file successfully created"),
                _(
                    "Zipped all vehicle configuration files into the file \n"
                    "{zip_fullpath}\n\n"
                    "Upload this file to the ArduPilot support forum to receive help\n"
                    "from the community.\n\n"
                    "If you have a problem during flight, also upload one single .bin file\n"
                    "from a problematic flight to a file sharing service and post a link\n"
                    "to it in the ArduPilot support forum."
                ).format(zip_fullpath=str(zip_path)),
            )

            return True

        except FileNotFoundError as e:
            error_msg = _("Failed to create zip file: {error}").format(error=str(e))
            logging_error(error_msg)
            show_error(_("Zip file creation failed"), error_msg)
            return False

        except OSError as e:
            error_msg = _("Failed to create zip file due to file system error: {error}").format(error=str(e))
            logging_error(error_msg)
            show_error(_("Zip file creation failed"), error_msg)
            return False

    # frontend_tkinter_parameter_editor.py API end

    # frontend_tkinter_parameter_editor_table.py API start

    def _filter_derived_parameters_for_manual_overrides(self, derived_params: ParDict) -> ParDict:
        """Exclude derived updates for parameters whose persisted value is manually overridden."""
        return ParDict(
            {
                param_name: derived_par
                for param_name, derived_par in derived_params.items()
                if param_name not in self.current_step_parameters
                or not self.current_step_parameters[param_name].is_manual_override
            }
        )

    def _repopulate_configuration_step_parameters(  # pylint: disable=too-many-locals, too-many-branches
        self,
    ) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
        """
        Process the configuration step for the current file and update the self.current_step_parameters.

        Returns:
            tuple: (ui_errors, ui_infos)

        """
        serial_source, keep_source_protocol = self._connection_rename_source()
        # Reset tracking sets before applying the step rules.
        self._added_parameters.clear()
        self._deleted_parameters.clear()

        # Process configuration step and get operations to apply
        (
            rebuilt_parameters,
            ui_errors,
            ui_infos,
            duplicates_to_remove,
            renames_to_apply,
            derived_params,
            autoimported_parameters,
        ) = self._config_step_processor.process_configuration_step(
            self.current_file,
            self.fc_parameters,
            serial_source=serial_source,
            keep_source_protocol=keep_source_protocol,
            reserved_destinations=self._explicitly_added_parameter_names(),
            fc_download_complete=self._flight_controller.parameter_download_complete,
        )
        self.current_step_parameters.clear()
        self.current_step_parameters.update(rebuilt_parameters)
        previous_renames = self._connection_renames
        self._connection_renames = {}
        self._autoimported_parameters = autoimported_parameters
        self._added_parameters.update(autoimported_parameters)
        derived_params = self._filter_derived_parameters_for_manual_overrides(derived_params)

        # Apply derived parameters to domain model using specialized setters
        for param_name, derived_par in derived_params.items():
            if param_name in self.current_step_parameters:
                # Update existing forced/derived parameter with new value using dedicated setter
                # The setter methods will raise ValueError for invalid parameters (not forced/derived, readonly, etc.)
                try:
                    self.current_step_parameters[param_name].set_forced_or_derived_value(float(derived_par.value))
                    if derived_par.comment:
                        self.current_step_parameters[param_name].set_forced_or_derived_change_reason(derived_par.comment)
                except (ValueError, TypeError) as e:
                    logging_error(
                        _("Failed to apply derived parameter %s: %s"),
                        param_name,
                        str(e),
                    )
            else:
                # Parameter not yet in file - add it to the GUI and track as added
                self.current_step_parameters[param_name] = self._config_step_processor.create_ardupilot_parameter(
                    param_name, derived_par, self.current_file, self.fc_parameters
                )
                self._added_parameters.add(param_name)

        self._apply_connection_renames(duplicates_to_remove, renames_to_apply)
        for source in previous_renames.keys() | self._connection_renames.keys():
            old = previous_renames.get(source, source)
            new = self._connection_renames.get(source, source)
            if old == new or new in self._retired_serial_protocols:
                continue
            # _rebuild_step_for_connection moves the active serial choice independently of file renames.
            if not (old.startswith("SERIAL") and old == f"{self._step_connection}_PROTOCOL"):
                self.upload_selection.follow_rename(old, new)
            self._staged_edits.rename_deletion(old, new)

        # Add forced parameters not yet in the file to both the GUI and the saved-changes tracker.
        # This runs unconditionally because forced_parameters are pre-computed before this method is called.
        for param_name, forced_par in self._local_filesystem.forced_parameters.get(self.current_file, ParDict()).items():
            if param_name not in self._local_filesystem.file_parameters.get(self.current_file, ParDict()):
                if param_name not in self.current_step_parameters:
                    self.current_step_parameters[param_name] = self._config_step_processor.create_ardupilot_parameter(
                        param_name, forced_par, self.current_file, self.fc_parameters
                    )
                self._added_parameters.add(param_name)

        # Process delete_parameters and add-from-FC derived entries from configuration steps
        step_info = self._local_filesystem.configuration_steps.get(self.current_file, {})
        if step_info:
            variables = self._config_step_processor.variables.copy()
            if self.fc_parameters:
                variables["fc_parameters"] = self.fc_parameters

            # Apply add_parameters: entries whose condition passed are stored in add_parameters;
            # add any that are not yet in current_step_parameters
            fc_parameters = self.fc_parameters
            for param_name, param in self._local_filesystem.add_parameters.get(self.current_file, ParDict()).items():
                if param_name not in self.current_step_parameters:
                    self.current_step_parameters[param_name] = self._config_step_processor.create_ardupilot_parameter(
                        param_name, param, self.current_file, fc_parameters
                    )
                    self._added_parameters.add(param_name)

            # Apply deletions - remove parameters from domain model and track them.
            # Note: compute_deletions is also called in calculate_derived_and_forced_param_changes to
            # update the pre-computed filesystem working copy; this separate call updates the live UI domain model.
            to_delete = self._local_filesystem.compute_deletions(self.current_file, step_info, variables)
            actually_deleted = [p for p in sorted(to_delete) if p in self.current_step_parameters]
            if actually_deleted:
                logging_info(_("Deleting parameters %s from '%s'"), actually_deleted, self.current_file)
            for param_name in to_delete:
                if param_name in self.current_step_parameters:
                    self._deleted_parameters.add(param_name)
                    del self.current_step_parameters[param_name]

        return ui_errors, ui_infos

    def _apply_connection_renames(self, duplicates: set[str], renames: list[tuple[str, str]]) -> None:
        """Apply the step's renames and track their file identities for later rebuilds."""
        file_parameters = self._local_filesystem.file_parameters.get(self.current_file, ParDict())
        for name in duplicates:
            if name in file_parameters:
                self._deleted_parameters.add(name)
            self.current_step_parameters.pop(name, None)
        for old_name, new_name in renames:
            if (original := file_parameters.get(old_name)) is None:
                continue
            # The saved serial editor state belongs to the old name
            original = parameter_without_serial_metadata(old_name, original)
            self.current_step_parameters[new_name] = self._config_step_processor.create_ardupilot_parameter(
                new_name, original, self.current_file, self.fc_parameters
            )
            self.current_step_parameters.pop(old_name, None)
            self._deleted_parameters.add(old_name)
            self._added_parameters.add(new_name)
            self._connection_renames[old_name] = new_name

    def _step_uploads_lua_script(self) -> bool:
        return any(
            remote_filename.lower().endswith(".lua")
            for _, remote_filename in self._local_filesystem.get_upload_files(self.current_file)
        )

    def _delete_parameters_absent_from_firmware(self) -> None:
        """Delete parameters the firmware reported as non-existent from the step and, on save, from its file."""
        absent = sorted(name for name in self._parameters_absent_from_firmware if name in self.current_step_parameters)
        if not absent:
            return
        # A newly uploaded script can register parameters even if scripting is already enabled.
        if self._step_uploads_lua_script():
            return
        # Keep dependent parameters when an enable change may expose them after the upload's reboot.
        # The reset workflow also uses the enable suffixes when reboot metadata is unavailable.
        fc_parameters = self.fc_parameters
        if any(
            name.endswith(_ENABLE_PARAMETER_SUFFIXES)
            and name in fc_parameters
            and not is_within_tolerance(fc_parameters[name], parameter.get_new_value())
            for name, parameter in self.current_step_parameters.items()
        ):
            return
        logging_info(_("Removing parameters %s from '%s': not available in this firmware"), absent, self.current_file)
        for param_name in absent:
            self._staged_edits.defer_absent(
                self._connection_rename_origin(param_name), self.current_step_parameters[param_name]
            )
            self._remove_parameter_from_current_step(param_name)

    def update_parameter_value(
        self,
        param_name: str,
        new_value: str,
        *,
        include_range_check: bool = True,
    ) -> ParameterValueUpdateResult:
        """Update a parameter value and describe the outcome for the UI layer."""
        param = self.current_step_parameters.get(param_name)
        if param is None:
            return ParameterValueUpdateResult(
                ParameterValueUpdateStatus.ERROR,
                title=_("Parameter not found"),
                message=_("Parameter {param_name} could not be located.").format(param_name=param_name),
            )

        return self.update_parameter_object(param, new_value, include_range_check=include_range_check)

    @staticmethod
    def update_parameter_object(
        param: ArduPilotParameter,
        new_value: str,
        *,
        include_range_check: bool = True,
        change_reason: str | None = None,
    ) -> ParameterValueUpdateResult:
        """Update a row and apply its optional reason once the value is accepted."""
        try:
            param.set_new_value(new_value, ignore_out_of_range=not include_range_check)
            status = ParameterValueUpdateStatus.UPDATED
        except ParameterUnchangedError:
            status = ParameterValueUpdateStatus.UNCHANGED
        except ParameterOutOfRangeError as exc:
            if include_range_check:
                return ParameterValueUpdateResult(
                    ParameterValueUpdateStatus.CONFIRM_OUT_OF_RANGE,
                    title=_("Out-of-range value"),
                    message=str(exc),
                )
            logging_exception(_("Parameter %s out of range: %s"), param.name, exc)
            return ParameterValueUpdateResult(
                ParameterValueUpdateStatus.ERROR,
                title=_("Out-of-range value"),
                message=str(exc),
            )
        except (ValueError, TypeError) as exc:
            logging_exception(_("Invalid value for %s: %s"), param.name, exc)
            return ParameterValueUpdateResult(
                ParameterValueUpdateStatus.ERROR,
                title=_("Invalid value"),
                message=str(exc),
            )
        if change_reason is not None and param.set_change_reason(change_reason):
            status = ParameterValueUpdateStatus.UPDATED
        return ParameterValueUpdateResult(status)

    def load_external_parameter_file(self, filepath: str) -> dict[str, ArduPilotParameter]:
        """Load a parameter file without adding it to the AMC-managed project files."""
        file_parameters = ParDict.from_file(filepath)
        return {
            param_name: self._config_step_processor.create_ardupilot_parameter(
                param_name,
                par,
                "",
                self.fc_parameters,
            )
            for param_name, par in file_parameters.items()
        }

    def get_fc_parameters_for_export(self) -> dict[str, ArduPilotParameter]:
        """Create independent parameter objects for the current FC values."""
        return data_model_parameter_export.create_fc_parameter_snapshot(self._config_step_processor, self.fc_parameters)

    @staticmethod
    def filter_parameters_for_export(
        parameters: dict[str, ArduPilotParameter], filters: data_model_parameter_export.ParameterExportFilters
    ) -> dict[str, ArduPilotParameter]:
        """Return parameters matching every selected export filter row."""
        return data_model_parameter_export.filter_parameters_for_export(parameters, filters)

    def export_parameters(
        self,
        parameters: dict[str, ArduPilotParameter],
        filename: str,
        annotate_doc: bool,
    ) -> None:
        """Export selected FC parameters without changing AMC project state."""
        data_model_parameter_export.export_parameters(
            parameters,
            filename,
            data_model_parameter_export.ParameterExportContext(
                annotate_doc=annotate_doc,
                doc_dict=self._local_filesystem.doc_dict,
                param_default_dict=self._local_filesystem.param_default_dict,
                vehicle_name=(
                    self._local_filesystem.get_vehicle_directory_name() if self._local_filesystem.vehicle_dir else ""
                ),
                flight_controller_info=self._flight_controller.info,
            ),
        )

    @staticmethod
    def parameters_as_par_dict(parameters: dict[str, ArduPilotParameter]) -> ParDict:
        """Convert parameter objects to the values expected by the FC upload workflow."""
        return convert_parameters_to_par_dict(parameters)

    def get_different_parameters(self) -> dict[str, ArduPilotParameter]:
        """
        Get parameters that are different from FC values or missing from FC.

        Returns:
            Dictionary of parameters that are different from FC

        """
        return self._config_step_processor.filter_different_parameters(self.current_step_parameters)

    def delete_parameter_from_current_file(self, param_name: str) -> None:
        """Record an explicit parameter deletion from the current step."""
        if self._serial_detour is not None and param_name == f"{self._serial_detour.port}_PROTOCOL":
            file_port = self._serial_detour.file_port
            self._serial_detour = SerialDetour(file_port, file_port, None)
        self._staged_edits.replace_membership(param_name, None, self._connection_rename_origin(param_name))
        self.upload_selection.forget(param_name)
        self._remove_parameter_from_current_step(param_name)

    def _remove_parameter_from_current_step(self, param_name: str) -> None:
        # If parameter was in original file, mark as deleted
        if param_name in self._local_filesystem.file_parameters.get(self.current_file, ParDict()):
            self._deleted_parameters.add(param_name)

        # If it was previously added in this session, remove from added set
        self._added_parameters.discard(param_name)

        # Remove from runtime state
        if param_name in self.current_step_parameters:
            del self.current_step_parameters[param_name]

    def get_possible_add_param_names(self) -> list[str]:
        """Return a sorted list of possible parameter names to add, or raise OperationNotPossibleError if not possible."""
        param_dict = self._local_filesystem.doc_dict or self.fc_parameters
        if not param_dict:
            raise OperationNotPossibleError(
                _("No apm.pdef.xml file and no FC connected. Not possible autocomplete parameter names.")
            )

        # Build set of currently active parameters from domain model
        active_params = set(self.current_step_parameters.keys())

        # Find parameters that aren't currently active
        possible_add_param_names = [param_name for param_name in param_dict if param_name not in active_params]
        possible_add_param_names.sort()
        return possible_add_param_names

    def add_parameter_to_current_file(
        self, param_name: str, *, prepare: Callable[[ArduPilotParameter], None] | None = None
    ) -> bool:
        """
        Add a parameter to the current file.

        Return True with the new row staged. An optional prepare callback can validate and edit it before staging.

        Raises InvalidParameterNameError or OperationNotPossibleError if not possible.
        """
        param_name = param_name.upper()
        if not param_name:
            raise InvalidParameterNameError(_("Parameter name can not be empty."))

        # Check if parameter already exists (in original file, added, or not deleted)
        original_file_params = self._local_filesystem.file_parameters.get(self.current_file, ParDict())
        is_in_original = param_name in original_file_params
        is_already_added = param_name in self._added_parameters
        is_deleted = param_name in self._deleted_parameters

        if (is_in_original and not is_deleted) or is_already_added:
            raise InvalidParameterNameError(_("Parameter already exists, edit it instead"))

        fc_parameters = self.fc_parameters
        if fc_parameters and param_name in fc_parameters:
            par = Par(fc_parameters[param_name], "")
        elif param_name in self._local_filesystem.doc_dict:
            par = Par(self._local_filesystem.param_default_dict.get(param_name, Par(0, "")).value, "")
        elif self._local_filesystem.doc_dict:
            if fc_parameters:
                raise InvalidParameterNameError(_("Parameter name not found in the flight controller or apm.pdef.xml."))
            raise InvalidParameterNameError(
                _("'{param_name}' not found in the apm.pdef.xml file.").format(param_name=param_name)
            )
        elif fc_parameters:
            raise InvalidParameterNameError(_("Parameter name not found in the flight controller."))
        else:
            raise OperationNotPossibleError(
                _("Can not add parameter when no FC is connected and no apm.pdef.xml file exists.")
            )

        # A re-added row starts at the controller/default value but is still compared with the saved row.
        parameter = self._config_step_processor.create_ardupilot_parameter(
            param_name, original_file_params.get(param_name, par), self.current_file, fc_parameters
        )
        if parameter.is_manual_override:
            parameter.set_manual_override(enabled=False)
        elif is_in_original and parameter.is_editable:
            parameter.restore_manual_override(enabled=False)
            initial_value = str(int(par.value)) if parameter.is_bitmask else str(par.value)
            with contextlib.suppress(ParameterUnchangedError):
                parameter.set_new_value(initial_value, ignore_out_of_range=True)
                parameter.set_change_reason("")
        if prepare is not None:
            prepare(parameter)
        self._staged_edits.replace_membership(param_name, parameter, self._connection_rename_origin(param_name))
        self.current_step_parameters[param_name] = parameter
        if not is_in_original:
            self._added_parameters.add(param_name)
        self._deleted_parameters.discard(param_name)
        return True

    def add_parameters_to_current_file(self, param_names: list[str]) -> tuple[list[str], list[str], list[str]]:
        """
        Add multiple parameters at once.

        Args:
            param_names: List of parameter names to add

        Returns:
            Tuple of (added, skipped, failed) parameter names
            - added: Parameters successfully added
            - skipped: Parameters that returned False from add_parameter_to_current_file
            - failed: Parameters that raised InvalidParameterNameError or OperationNotPossibleError
                      (includes already existing parameters, invalid names, or missing data sources)

        """
        added: list[str] = []
        skipped: list[str] = []
        failed: list[str] = []

        for param_name in param_names:
            try:
                if self.add_parameter_to_current_file(param_name):
                    added.append(param_name)
                else:
                    skipped.append(param_name)
            except (InvalidParameterNameError, OperationNotPossibleError):
                failed.append(param_name)

        return added, skipped, failed

    @staticmethod
    def generate_bulk_add_feedback_message(added: list[str], skipped: list[str], failed: list[str]) -> tuple[str, str, str]:
        """
        Generate feedback message for bulk parameter addition.

        Args:
            added: List of successfully added parameter names
            skipped: List of skipped parameter names (already exist)
            failed: List of failed parameter names (invalid or errors)

        Returns:
            Tuple of (message_type, title, message) where:
            - message_type: "success", "warning", "error", or "info"
            - title: The popup title
            - message: The detailed message text

        """
        # All parameters added successfully
        if added and not skipped and not failed:
            return "success", _("Success"), _("Successfully added %d parameter(s).") % len(added)

        # Partial success - some added, some skipped or failed
        if added and (skipped or failed):
            msg_parts = [_("Added %d parameter(s).") % len(added)]
            if skipped:
                msg_parts.append(_("Skipped %d parameter(s): %s") % (len(skipped), ", ".join(skipped)))
            if failed:
                msg_parts.append(_("Failed %d parameter(s): %s") % (len(failed), ", ".join(failed)))
            return "warning", _("Partial Success"), "\n".join(msg_parts)

        # All parameters already exist (skipped only)
        if skipped and not added and not failed:
            return "info", _("No Changes"), _("All %d parameter(s) already exist in the file.") % len(skipped)

        # All parameters failed (no adds or skips)
        if failed and not added and not skipped:
            return "error", _("Error"), _("Failed to add all %d parameter(s): %s") % (len(failed), ", ".join(failed))

        # Mixed skipped and failed, but nothing added
        if (skipped or failed) and not added:
            msg_parts = []
            if skipped:
                msg_parts.append(_("Skipped %d parameter(s): %s") % (len(skipped), ", ".join(skipped)))
            if failed:
                msg_parts.append(_("Failed %d parameter(s): %s") % (len(failed), ", ".join(failed)))
            return "error", _("No Parameters Added"), "\n".join(msg_parts)

        # Fallback for unexpected state
        logging_error("Unexpected bulk add result - added: %s, skipped: %s, failed: %s", added, skipped, failed)
        return "error", _("Error"), _("Unexpected result during bulk parameter addition.")

    def should_display_bitmask_parameter_editor_usage(self, param_name: str) -> bool:
        return self.current_step_parameters[param_name].is_editable and self.current_step_parameters[param_name].is_bitmask

    def get_parameters_as_par_dict(self, param_names: list[str] | None = None) -> ParDict:
        """
        Extract Par objects from ArduPilotParameter domain models.

        This method converts the domain model objects to data transfer objects (Par)
        that can be used for file operations or flight controller uploads.

        Args:
            param_names: Optional list of parameter names to include.
                        If None, includes all parameters.

        Returns:
            ParDict containing Par objects with current values and change reasons

        """
        if param_names is None:
            param_names = list(self.current_step_parameters.keys())

        return ParDict(
            {
                name: Par(
                    self.current_step_parameters[name].get_new_value(),
                    self.current_step_parameters[name].change_reason_for_file,
                )
                for name in param_names
                if name in self.current_step_parameters
            }
        )

    def _has_unsaved_changes(self) -> bool:
        """
        Check if any changes have been made that need to be saved.

        This includes:
        - User edits to parameter values
        - Derived parameter changes (tracked via is_dirty)
        - Forced parameter changes (tracked via is_dirty)
        - Connection renaming changes (tracked via _added_parameters and _deleted_parameters)
        - Parameter additions
        - Parameter deletions

        Returns:
            True if there are unsaved changes, False otherwise

        """
        # Check for structural changes (additions/deletions, including from renames)
        if self._added_parameters or self._deleted_parameters:
            return True
        if self._serial_detour_to_save() != SerialDetour.load_from(
            self._local_filesystem.file_parameters.get(self.current_file, ParDict())
        ):
            return True

        saved_names = self._local_filesystem.file_parameters.get(self.current_file, ParDict())
        if self._kept_rangefinder_protocols() != {name for name in saved_names if self._is_kept_rangefinder_protocol(name)}:
            return True

        # Check individual parameter edits (value or comment changes)
        return any(param.is_dirty for param in self.current_step_parameters.values())

    def get_last_configuration_step_number(self) -> int | None:
        """
        Get the last configuration step number by scanning actual .param files on disk.

        This method gets the highest step number from all .param files in the vehicle directory to
        ensure that if users have manually added or deleted files, the progress bar reflects the actual
        configuration files available on disk, not a possibly outdated and/or incomplete JSON configuration.

        Returns:
            The highest step number found in the .param files, plus 1 (for consistency
            with how the progress bar uses this value), or None if no files found.

        """
        # Always rely on actual files on disk, not configuration_phases which might be outdated
        if self._local_filesystem.configuration_phases and self._local_filesystem.file_parameters:
            # Get all filenames and extract their step numbers
            max_step_nr = 0
            for filename in self._local_filesystem.file_parameters:
                # Extract the first two characters as the step number
                if len(filename) >= 2 and filename[:2].isdigit():
                    step_nr = int(filename[:2])
                    max_step_nr = max(max_step_nr, step_nr)

            # Return max_step_nr + 1 for consistency with progress bar expectations
            if max_step_nr > 0:
                return max_step_nr + 1

        return None

    def get_sorted_phases_with_end_and_weight(self, last_step_nr: int) -> dict[str, PhaseData]:
        return self._local_filesystem.get_sorted_phases_with_end_and_weight(last_step_nr)

    def get_vehicle_directory(self) -> str:
        return self._local_filesystem.vehicle_dir

    def loaded_step_paths(self) -> tuple[Path, ...]:
        """Snapshot the step paths protected from downloads without accessing the filesystem."""
        if not self._protect_loaded_steps:
            return ()
        names = set(self.parameter_files())
        if self.current_file:
            names.add(self.current_file)
        directory = Path(self.get_vehicle_directory())
        return tuple(directory / name for name in names)

    def parameter_files(self) -> list[str]:
        return list(self._local_filesystem.file_parameters.keys())

    def parameter_documentation_available(self) -> bool:
        return bool(self._local_filesystem.doc_dict)

    def get_configuration_step_definition(self, filename: str | None = None) -> dict[str, Any]:
        return deepcopy(self._local_filesystem.configuration_steps.get(filename or self.current_file, {}))

    def get_parameter_metadata(self, name: str) -> dict[str, Any]:
        return deepcopy(self._local_filesystem.doc_dict.get(name, {}))

    def documented_parameter_names(self) -> list[str]:
        return list(self._local_filesystem.doc_dict)

    def get_parameter_default(self, name: str) -> float | None:
        default = self._local_filesystem.param_default_dict.get(name)
        return default.value if default is not None else None

    def parameter_default_names(self) -> list[str]:
        """List names in the project's loaded firmware defaults."""
        return list(self._local_filesystem.param_default_dict)

    def get_phase_for_step(self, filename: str) -> str | None:
        if not filename[:2].isdigit():
            return None
        number = int(filename[:2])
        last_file_nr = max(self.get_last_configuration_step_number() or 0, number + 1)
        phases = self.get_sorted_phases_with_end_and_weight(last_file_nr)
        return next(
            (
                name
                for name, phase in phases.items()
                if "start" in phase and "end" in phase and phase["start"] <= number < phase["end"]
            ),
            None,
        )

    def has_unsaved_changes(self) -> bool:
        return self._has_unsaved_changes()

    def get_step_file_parameters(self, filename: str) -> ParDict:
        return deepcopy(self._local_filesystem.file_parameters.get(filename, ParDict()))

    def get_last_uploaded_step(self) -> str | None:
        return self._local_filesystem.read_last_uploaded_filename() or None

    def get_vehicle_components(self) -> dict[str, Any]:
        return deepcopy((self._local_filesystem.vehicle_components_fs.data or {}).get("Components", {}))

    def project_identity(self) -> dict[str, str]:
        return {
            "vehicle_type": str(self._local_filesystem.vehicle_type),
            "project_firmware_version": str(self._local_filesystem.fw_version),
            "vehicle_dir": self.get_vehicle_directory(),
        }

    def set_manual_override(self, name: str, enabled: bool) -> bool:
        """Set a current row's manual override and report whether it changed."""
        if name not in self.current_step_parameters:
            raise InvalidParameterNameError(name)
        return self._staged_edits.set_manual_override(
            self.current_step_parameters[name], enabled, self._connection_rename_origin(name)
        )

    def _connection_rename_origin(self, name: str) -> str:
        return next((original for original, renamed in self._connection_renames.items() if renamed == name), name)

    def set_change_reason(self, name: str, reason: str) -> bool:
        if name not in self.current_step_parameters:
            raise InvalidParameterNameError(name)
        return self.current_step_parameters[name].set_change_reason(reason)

    def get_parameter_choices(self, parameter_name: str) -> dict[str, str]:
        """Return loaded enum choices without exposing filesystem internals."""
        metadata = self._local_filesystem.doc_dict.get(parameter_name, {})
        return dict(metadata.get("values", {}))

    def configuration_phases(self) -> dict[str, PhaseData]:
        return self._local_filesystem.configuration_phases

    def _write_current_file(self) -> None:
        self._local_filesystem.write_last_uploaded_filename(self.current_file)

    def _export_current_file(self, annotate_doc: bool) -> None:
        # Convert domain model parameters to Par objects for export
        export_params = self.get_parameters_as_par_dict()
        self._save_serial_protocol_disables(export_params)
        if (detour := self._serial_detour_to_save()) is not None:
            detour.save_to(export_params)

        # Export to file
        self._local_filesystem.export_to_param(export_params, self.current_file, annotate_doc)

        # Update the filesystem's file_parameters to match what was saved
        self._local_filesystem.file_parameters[self.current_file] = export_params

        self._added_parameters.clear()
        self._deleted_parameters.clear()
        for name in self._staged_edits.changed_membership():
            self._retired_serial_protocols.pop(name, None)
        self._staged_edits.reset()
        self._autoimported_parameters.clear()
        self._connection_renames.clear()
        self._active_serial_protocol_restored = False
        # copy parameters new values to their _values_on_file
        for param in self.current_step_parameters.values():
            param.copy_new_value_to_file()

    def _save_serial_protocol_disables(self, export_params: ParDict) -> None:
        """Keep the disable marker through saves and edits to a retained row's reason."""
        saved = self._local_filesystem.file_parameters.get(self.current_file, ParDict())
        for name, row in export_params.items():
            if row.value != -1 or name in self._staged_edits.changed_membership():
                continue
            retirement = self._retired_serial_protocols.get(name)
            if (retirement is not None and retirement.disabled_by_editor) or self._was_serial_protocol_disabled(
                name, saved.get(name)
            ):
                export_params[name] = mark_serial_protocol_disabled(row)
        for name in self._kept_rangefinder_protocols():
            if name in export_params:
                export_params[name] = mark_serial_protocol_kept(export_params[name])

    def open_documentation_in_browser(self, filename: str) -> None:
        _blog_text, blog_url = self.get_documentation_text_and_url("blog", filename)
        _wiki_text, wiki_url = self.get_documentation_text_and_url("wiki", filename)
        _external_tool_text, external_tool_url = self.get_documentation_text_and_url("external_tool", filename)
        if wiki_url:
            webbrowser_open_url(url=wiki_url, new=0, autoraise=False)
        if external_tool_url:
            webbrowser_open_url(url=external_tool_url, new=0, autoraise=False)
        if blog_url:
            webbrowser_open_url(url=blog_url, new=0, autoraise=True)

    # frontend_tkinter_parameter_editor_table.py API end

    # frontend_tkinter_parameter_editor_documentation_frame.py API start
    def get_documentation_text_and_url(self, key: str, filename: str | None = None) -> tuple[str, str]:
        if filename is None:
            filename = self.current_file
        return self._local_filesystem.get_documentation_text_and_url(filename, key)

    def get_why_why_now_tooltip(self) -> str:
        why_tooltip_text = self._local_filesystem.get_seq_tooltip_text(self.current_file, "why")
        why_now_tooltip_text = self._local_filesystem.get_seq_tooltip_text(self.current_file, "why_now")
        tooltip_lines: list[str] = []
        if why_tooltip_text:
            label = _("Why: ")
            tooltip_lines.append(textwrap.fill(label + _(why_tooltip_text), width=80, subsequent_indent=" " * len(label)))
        if why_now_tooltip_text:
            label = _("Why now: ")
            tooltip_lines.append(textwrap.fill(label + _(why_now_tooltip_text), width=80, subsequent_indent=" " * len(label)))
        return "\n".join(tooltip_lines)

    def get_documentation_frame_title(self) -> str:
        if self.current_file:
            title = _("{current_file} Documentation")
            return title.format(current_file=self.current_file)
        return _("Documentation")

    def parse_mandatory_level_percentage(self, text: str) -> tuple[int, str]:
        """
        Parse and validate the mandatory level percentage from text.

        Args:
            text: The text containing the mandatory level information

        Returns:
            tuple: (percentage_value, tooltip_text)
                   percentage_value: 0-100 for valid percentage, 0 for invalid
                   tooltip_text: Formatted tooltip text

        """
        current_file = self.current_file or ""
        try:
            # Extract up to 3 digits from the start of the mandatory text
            percentage = int("".join([c for c in text[:3] if c.isdigit()]))
            if 0 <= percentage <= 100:
                tooltip = _("This configuration step ({current_file} intermediate parameter file) is {percentage}% mandatory")
                return percentage, tooltip.format(current_file=current_file, percentage=percentage)
            raise ValueError
        except ValueError:
            tooltip = _("Mandatory level not available for this configuration step ({current_file})")
            return 0, tooltip.format(current_file=current_file)

    # frontend_tkinter_parameter_editor_documentation_frame.py API end

    # plugin API begin

    def get_plugin(self, filename: str) -> dict | None:
        plugin = self._local_filesystem.get_plugin(filename)
        if plugin is None:
            return None

        condition = plugin.get("if")
        if condition is None:
            return plugin

        variables = self._config_step_processor.variables.copy()
        variables["fc_parameters"] = self.fc_parameters.copy()
        variables["is_fc_link_connected"] = self.is_fc_link_connected
        saved_parameters, _first_file = self._local_filesystem.compound_params(skip_default=True)
        variables["saved_parameters"] = {name: parameter.value for name, parameter in saved_parameters.items()}

        try:
            if not bool(safe_evaluate(str(condition), variables)):
                return None
        except ConfigurationStepEvalError as e:
            logging_warning(_("Plugin condition '%s' could not be evaluated: %s"), condition, e)
            return None

        # Keep plugin JSON as the single source of truth for conditions while
        # returning only UI-facing plugin metadata to the frontend.
        plugin_copy = dict(plugin)
        plugin_copy.pop("if", None)
        return plugin_copy

    def get_component_editor_deps(self) -> ComponentEditorDeps:
        """
        Return the collaborators needed to construct an embedded component editor.

        Prefer this over accessing ``_local_filesystem`` directly from the GUI layer.
        Only ``ComponentEditorWindow`` should consume these deps.
        """
        return ComponentEditorDeps(
            local_filesystem=self._local_filesystem,
            fc_parameters=self.fc_parameters,
        )

    def get_log_analysis_context_inputs(
        self,
        *,
        apm_doc: APMDoc | None = None,
    ) -> LogAnalysisInputs:
        """
        Return a defensive snapshot of project data needed by log analysis.

        ``apm_doc`` lets the frontend/backend orchestration pass metadata that
        was already loaded for a selected log. The data model only snapshots
        already available values; it does not fetch files or network resources.
        """
        return LogAnalysisInputs.from_filesystem(self._local_filesystem, apm_doc=apm_doc)

    def get_current_component(self) -> str | None:
        """Get the component name associated with the current configuration step, or None."""
        return self.get_step_component(self.current_file)

    def get_step_component(self, step: str) -> str | None:
        """Get the component associated with a configuration step."""
        return self._local_filesystem.get_component(step)

    def _has_component_unsaved_changes(self) -> bool:
        """Return True if the in-memory component data differs from what was last saved to disk."""
        return self._local_filesystem.vehicle_components_fs.has_unsaved_changes("Components")

    def expected_derived_values(self, step: str | None = None) -> ParDict:
        """Evaluate component-derived values without changing staged edits."""
        step = self.current_file if step is None else step
        variables = self._config_step_processor.variables.copy()
        if self.fc_parameters:
            variables["fc_parameters"] = self.fc_parameters
        values, _errors = self._local_filesystem.evaluate_step_parameters(
            step,
            self.get_configuration_step_definition(step),
            "derived",
            variables,
            ignore_fc_derived_param_warnings=True,
        )
        return values

    def revert_vehicle_components(self) -> None:
        """
        Revert in-memory component data to the last version saved to (or loaded from) disk.

        Delegates to ``vehicle_components_fs.revert_key_in_place()`` so that the
        restored dict is the same object already referenced by expression evaluators.
        """
        self._local_filesystem.vehicle_components_fs.revert_key_in_place("Components")

    def _current_connection(self) -> str:
        expression = self._current_rename_connection_expression()
        if expression is None:
            return ""
        try:
            result = safe_evaluate(expression, self._config_step_processor.variables)
        except ConfigurationStepEvalError:
            return ""
        return result if isinstance(result, str) else ""

    @staticmethod
    def _is_unset(connection: str) -> bool:
        return connection in {"", "None"}

    def _remember_step_connection(self) -> None:
        """Store the connection that the loaded rows belong to."""
        self._unset_component_port = self._find_unset_component_port()
        self._step_connection = self._unset_component_port or self._current_connection()
        if ConfigurationStepProcessor.is_serial_port(self._step_connection):
            self._serial_detour = None  # its settings have moved to the selected port

    def _find_unset_component_port(self) -> str:
        """
        Find the rangefinder's serial port in the step file when the component has no connection.

        Projects can configure a rangefinder in the step without a Rangefinder component. Treating its port as
        the current connection lets a connection change move that port's settings and offer to disable it.
        """
        if (
            not self._is_rangefinder_step()
            or self._serial_detour is not None
            or not self._is_unset(self._current_connection())
        ):
            return ""
        return self._rangefinder_port_in_file()

    def _is_rangefinder_step(self) -> bool:
        return self.get_current_component() == "Rangefinder"

    def _rangefinder_port_in_file(self) -> str:
        """
        Return the serial port that the step file gives to RNGFND1, or an empty string if that is not certain.

        The component's port has the reason that this step gives it. Without such a port, a single Rangefinder port
        is the first sensor's if RNGFND1 is a serial sensor and the component has not left another port.
        Otherwise it can belong to a second rangefinder.
        """
        rows = self._local_filesystem.file_parameters.get(self.current_file, ParDict())
        ports = self._rangefinder_ports({name: row.value for name, row in rows.items()})
        component_ports = [port for port in ports if self._is_port_set_by_component(port)]
        if component_ports:
            return component_ports[0] if len(component_ports) == 1 else ""
        if any(self._is_disabled_rangefinder_protocol(name) or self._is_kept_rangefinder_protocol(name) for name in rows):
            return ""
        fc_parameters = self.fc_parameters
        type_row = rows.get("RNGFND1_TYPE")
        sensor_type = type_row.value if type_row is not None else fc_parameters.get("RNGFND1_TYPE")
        if sensor_type is not None:
            type_number = rangefinder_parameter_integer(sensor_type)
            if type_number is None or rangefinder_ports_for_type(type_number) != SERIAL_PORTS:
                return ""  # An unknown or non-serial first sensor cannot identify the port.
        selected = self._current_connection()
        if (
            fc_parameters
            and ConfigurationStepProcessor.is_serial_port(selected)
            and f"{selected}_PROTOCOL" not in fc_parameters
        ):
            return ""  # the flight controller can still report that the first sensor is already on the selected port
        known_ports = self._rangefinder_ports({**fc_parameters, **{name: row.value for name, row in rows.items()}})
        return known_ports[0] if len(known_ports) == 1 and known_ports[0] in ports else ""

    def _rangefinder_ports(self, values: dict[str, float]) -> list[str]:
        """Return the serial ports that have the Rangefinder protocol, without those that the component has left."""
        return [
            port
            for name, value in values.items()
            if ConfigurationStepProcessor.is_serial_port(port := name.removesuffix("_PROTOCOL"))
            and value == RANGEFINDER_SERIAL_PROTOCOL
            and not self._is_kept_rangefinder_protocol(name)
        ]

    def _is_port_set_by_component(self, port: str) -> bool:
        """Whether the protocol row in the step file has the reason that this step gives to the component's port."""
        name = f"{port}_PROTOCOL"
        row = self._local_filesystem.file_parameters.get(self.current_file, ParDict()).get(name)
        step = self._local_filesystem.configuration_steps.get(self.current_file, {})
        reason = step.get("derived_parameters", {}).get(name, {}).get("Change Reason")
        if row is None or not reason:
            return False
        return SerialDetour.parameter_without_metadata(name, row).comment in {reason, _(reason)}

    def _has_port_settings_in_file(self, port: str) -> bool:
        """Whether the step file has settings for the port besides its protocol."""
        prefixes = ConfigurationStepProcessor.serial_port_prefixes(port)
        parameters = self._local_filesystem.file_parameters.get(self.current_file, ParDict())
        return any(name.startswith(prefixes) and name != f"{port}_PROTOCOL" for name in parameters)

    def _set_serial_protocol_row(self, name: str, par: Par, *, prefer_derived: bool = False) -> bool:
        """Show the protocol row with the given value and reason, adding it when missing."""
        file_parameters = self._local_filesystem.file_parameters.get(self.current_file, ParDict())
        row_created = name not in self.current_step_parameters
        if row_created:
            on_file = file_parameters.get(name, par)
            self.current_step_parameters[name] = self._config_step_processor.create_ardupilot_parameter(
                name, on_file, self.current_file, self.fc_parameters
            )
        parameter = self.current_step_parameters[name]
        reason = par.comment or ""
        had_override = parameter.manual_override_for_file
        if not parameter.is_readonly:
            if reason.startswith(MANUAL_OVERRIDE_PREFIX):
                parameter.restore_manual_override(enabled=True)
                reason = reason.removeprefix(MANUAL_OVERRIDE_PREFIX).lstrip(" ")
            elif prefer_derived and parameter.is_derived and not row_created:
                # The selected port's computed protocol takes precedence over an ordinary snapshot.
                return True
            elif not (parameter.is_derived or parameter.is_forced):
                parameter.restore_manual_override(enabled=False)
        result = self.update_parameter_value(name, str(par.value), include_range_check=False)
        if result.status is ParameterValueUpdateStatus.ERROR:
            if row_created:
                del self.current_step_parameters[name]
            elif parameter.manual_override_for_file != had_override:
                parameter.restore_manual_override(had_override)
            return False
        parameter.set_change_reason(reason)
        self._deleted_parameters.discard(name)
        if name not in file_parameters:
            self._added_parameters.add(name)
        return True

    def _snapshot_retired_serial_protocol_edits(self) -> None:
        """Capture edits to retained protocols under their physical port names before rebuilding."""
        for name, retirement in self._retired_serial_protocols.items():
            if (parameter := self.current_step_parameters.get(name)) is not None:
                retirement.kept = Par(parameter.get_new_value(), parameter.change_reason_for_file)

    def _apply_retired_serial_protocol(self, name: str, previous: Par, kept: Par) -> bool:
        """Keep the old port's own protocol and restore an active protocol renamed from it."""
        target_name = self._connection_renames.get(name, "")
        if (
            target_name in self.current_step_parameters
            and target_name not in self._staged_edits.changed_membership()
            and not self._set_serial_protocol_row(target_name, previous, prefer_derived=True)
        ):
            logging_warning("Could not restore the serial protocol on %s.", target_name)
        if name in self._staged_edits.changed_membership():
            return True  # Explicit additions and deletions take precedence over the retained row.
        return self._set_serial_protocol_row(name, kept)

    def _can_reactivate_saved_serial_protocol(self, port: str, active_protocol: Par | None) -> bool:
        """
        Tell whether a move can reuse the destination's unchanged protocol row.

        The connection editor must have disabled it, or the user kept it when the rangefinder left the port.
        """
        if (
            port == self._step_connection
            or not ConfigurationStepProcessor.is_serial_port(port)
            or active_protocol is None
            or active_protocol.value == -1
        ):
            return False
        name = f"{port}_PROTOCOL"
        row = self.current_step_parameters.get(name)
        saved = self._local_filesystem.file_parameters.get(self.current_file, ParDict()).get(name)
        return (
            row is not None
            and row.is_editable
            and not row.is_dirty
            and (
                (row.get_new_value() == -1 and self._was_serial_protocol_disabled(name, saved))
                or name in self._kept_rangefinder_protocols()
            )
            and name not in self._staged_edits.changed_membership()
        )

    @staticmethod
    def _was_serial_protocol_disabled(name: str, saved: Par | None) -> bool:
        port, _separator, field = name.partition("_")
        if saved is None or saved.value != -1 or field != "PROTOCOL" or not ConfigurationStepProcessor.is_serial_port(port):
            return False
        row = SerialDetour.parameter_without_metadata(name, saved)
        return serial_disable_reason(name, row) is not None or row.comment in {
            "Disable the previously selected serial connection",
            _("Disable the previously selected serial connection"),
        }

    def _reactivate_selected_serial_protocol(self, active_protocol: Par | None, *, restore_protocol: bool) -> None:
        """Selecting a port again undoes what was kept or disabled when it was left."""
        name = f"{self._step_connection}_PROTOCOL"
        retirement = self._retired_serial_protocols.pop(name, None)
        if retirement is None and not restore_protocol:
            return
        protocol = active_protocol or (retirement.previous if retirement is not None else None)
        if protocol is not None and name not in self._staged_edits.changed_membership():
            self._active_serial_protocol_restored = self._set_serial_protocol_row(name, protocol, prefer_derived=True)
            if not self._active_serial_protocol_restored:
                logging_warning("Could not restore the serial protocol on %s.", name)

    def retire_serial_protocol(self, port: str, previous: Par, *, disable: bool) -> bool:
        """
        Record that the user left a serial port, keeping or disabling its protocol on the port's own name.

        Args:
            port: The serial port that is no longer selected, e.g. SERIAL3.
            previous: The protocol row captured by serial_protocol_snapshot() before the connection change.
            disable: Stage -1 for the old port instead of keeping its previous assignment.

        Returns:
            False when the protocol row could not be shown.

        """
        name = f"{port}_PROTOCOL"
        kept = Par(-1.0, _("Disable the previously selected serial connection")) if disable else previous
        if not self._apply_retired_serial_protocol(name, previous, kept):
            return False
        if disable and self._staged_edits.is_added(name):
            # The confirmed disable supersedes the earlier manual addition.
            if not self._set_serial_protocol_row(name, kept):
                return False
            self._staged_edits.forget_membership(name)
        self._retired_serial_protocols[name] = _RetiredSerialProtocol(previous, kept, disable)
        return True

    def _current_rename_connection_expression(self) -> str | None:
        expression = self._local_filesystem.configuration_steps.get(self.current_file, {}).get("rename_connection")
        return str(expression) if expression else None

    def _file_serial_source(self) -> str:
        """Find the file port that owns the current connection settings."""
        if not ConfigurationStepProcessor.is_serial_port(self._step_connection):
            if self._serial_detour is not None:
                return self._serial_detour.file_port
            source = self._configured_serial_source() if not self._step_connection else ""
            if not source and self._is_rangefinder_step():
                # Never guess: the other serial rows can belong to a second rangefinder or to a disabled port
                return self._rangefinder_port_in_file() or _NO_SERIAL_PORT
            return source
        return self._source_of_selected_serial_port()

    def _source_of_selected_serial_port(self) -> str:
        """Trace a selected port back to the file, including moves deferred by a partial download."""
        for source, target in self._connection_renames.items():
            if target.startswith(f"{self._step_connection}_"):
                return source.partition("_")[0]
            if target.startswith(f"BRD_SER{self._step_connection.removeprefix('SERIAL')}_"):
                return "SERIAL" + source.split("_", maxsplit=2)[1].removeprefix("SER")  # codespell:ignore
        # A partial download can leave the component's selected port without any rows.
        # Retry the file lookup once the controller has reported its protocol.
        if (
            self._is_rangefinder_step()
            and self._step_connection == self._current_connection()
            and f"{self._step_connection}_PROTOCOL" not in self.current_step_parameters
        ):
            return self._configured_serial_source() or self._rangefinder_port_in_file() or _NO_SERIAL_PORT
        return self._step_connection

    def _configured_serial_source(self) -> str:
        """Use the configured port on load if its rows are already in the file."""
        port = self._current_connection()
        if not ConfigurationStepProcessor.is_serial_port(port):
            return ""
        prefixes = ConfigurationStepProcessor.serial_port_prefixes(port)
        parameters = self._local_filesystem.file_parameters.get(self.current_file, ParDict())
        name = f"{port}_PROTOCOL"
        if not self._has_port_settings_in_file(port) and (
            self._is_disabled_rangefinder_protocol(name) or self._is_kept_rangefinder_protocol(name)
        ):
            return self._rangefinder_port_in_file()  # only the protocol stayed when the rangefinder left this port
        return port if any(name.startswith(prefixes) for name in parameters) else ""

    def _connection_rename_source(self) -> tuple[str, bool]:
        """Return the file port and whether its protocol stays on its own row."""
        source = self._file_serial_source()
        return (
            source,
            self._serial_detour is not None
            or self._has_unsaved_serial_protocol(self._step_connection)
            or self._is_disabled_rangefinder_protocol(f"{source}_PROTOCOL"),
        )

    def _is_disabled_rangefinder_protocol(self, name: str) -> bool:
        """Whether the file row only disables a port that the rangefinder has left. Such a row belongs to its port."""
        saved = self._local_filesystem.file_parameters.get(self.current_file, ParDict()).get(name)
        return self._is_rangefinder_step() and self._was_serial_protocol_disabled(name, saved)

    def _is_kept_rangefinder_protocol(self, name: str) -> bool:
        """Whether the user kept this file row when the rangefinder left its port."""
        saved = self._local_filesystem.file_parameters.get(self.current_file, ParDict()).get(name)
        return (
            self._is_rangefinder_step()
            and saved is not None
            and saved.value == RANGEFINDER_SERIAL_PROTOCOL
            and serial_kept_reason(name, SerialDetour.parameter_without_metadata(name, saved)) is not None
        )

    def _kept_rangefinder_protocols(self) -> set[str]:
        """Return the rows with the Rangefinder protocol on the ports that the rangefinder has left."""
        selected = self._current_connection()
        if not self._is_rangefinder_step():
            return set()
        left_ports = {name.removesuffix("_PROTOCOL") for name in self._retired_serial_protocols}
        if self._serial_detour is not None or f"{selected}_PROTOCOL" in self.current_step_parameters:
            left_ports.add(self._rangefinder_port_in_file())
        return {
            name
            for name, row in self.current_step_parameters.items()
            if (port := name.removesuffix("_PROTOCOL")) not in {selected, name}
            and row.get_new_value() == RANGEFINDER_SERIAL_PROTOCOL
            and name not in self._staged_edits.changed_membership()
            and (port in left_ports or self._is_kept_rangefinder_protocol(name))
        }

    def _explicitly_added_parameter_names(self) -> Iterable[str]:
        """Return names reserved by rows explicitly added or replaced in the editor."""
        return self._staged_edits.added_names()

    def _load_serial_detour(self) -> None:
        """
        Load a persisted detour when opening a step with no serial connection selected.

        The rangefinder also needs it when the separate component editor has selected a serial port meanwhile.
        """
        self._serial_detour = None
        if self._is_rangefinder_step() or not ConfigurationStepProcessor.is_serial_port(self._current_connection()):
            self._serial_detour = SerialDetour.load_from(
                self._local_filesystem.file_parameters.get(self.current_file, ParDict())
            )

    def _serial_detour_to_save(self) -> SerialDetour | None:
        detour = self._serial_detour
        if detour is not None and detour.storage_parameter(self.current_step_parameters) is not None:
            return detour
        return None

    def _rebuild_step_for_connection(self) -> tuple[list[tuple[str, str]], list[tuple[str, str]]]:
        """Rebuild the rows and apply a protocol recovered from an earlier connection."""
        if not self._step_connection:
            self._load_serial_detour()
        new_connection = self._current_connection()
        if self._is_unset(new_connection) and self._unset_component_port:
            # Newly downloaded values can invalidate the guess made when the step opened.
            self._remember_step_connection()
            new_connection = self._step_connection
        else:
            self._unset_component_port = ""
        active_protocol = self.serial_protocol_snapshot(self._step_connection)
        restore_protocol = self._will_restore_serial_protocol(self._step_connection, new_connection) or (
            new_connection == self._step_connection and self._has_unsaved_serial_protocol(new_connection)
        )
        was_serial = ConfigurationStepProcessor.is_serial_port(self._step_connection)
        is_serial = ConfigurationStepProcessor.is_serial_port(new_connection)
        if was_serial and not is_serial:
            file_port = self._file_serial_source()
            port = self._step_connection if active_protocol is not None else file_port
            self._serial_detour = SerialDetour(port, file_port, active_protocol)
        elif self._serial_detour is not None:
            active_protocol = self._serial_detour.protocol
        if active_protocol is not None and new_connection != self._step_connection:
            self.upload_selection.follow_rename(
                f"{self._step_connection}_PROTOCOL" if was_serial else None,
                f"{new_connection}_PROTOCOL" if is_serial else None,
            )
        messages = self._repopulate_configuration_step_parameters()
        self._step_connection = new_connection
        self._active_serial_protocol_restored = False
        self._restore_unsaved_parameter_membership()
        if is_serial:
            self._reactivate_selected_serial_protocol(active_protocol, restore_protocol=restore_protocol)
            self._serial_detour = None
        return messages

    def _will_restore_serial_protocol(self, old: str, new: str) -> bool:
        """Whether selecting the port will restore a protocol saved before the move."""
        if not ConfigurationStepProcessor.is_serial_port(new) or old == new:
            return False
        if self._serial_detour is not None:
            return self._serial_detour.protocol is not None
        return self._can_reactivate_saved_serial_protocol(new, self._active_serial_protocol(old)) or (
            f"{new}_PROTOCOL" not in self.current_step_parameters and self._has_unsaved_serial_protocol(old)
        )

    def _has_unsaved_serial_protocol(self, port: str) -> bool:
        """Whether the active protocol was added or restored independently of a file rename."""
        name = f"{port}_PROTOCOL"
        file_parameters = self._local_filesystem.file_parameters.get(self.current_file, ParDict())
        return (
            ConfigurationStepProcessor.is_serial_port(port)
            and name not in self._staged_edits.changed_membership()
            and name not in self._connection_renames.values()
            and (
                (name in self._added_parameters and name not in file_parameters)
                or (
                    self._active_serial_protocol_restored
                    and port == self._step_connection
                    and name in self.current_step_parameters
                )
            )
        )

    def _can_reactivate_retired_serial_protocol(self, name: str) -> bool:
        return name in self._retired_serial_protocols and name not in self._staged_edits.changed_membership()

    def apply_component_changes(
        self,
        components: dict,
        dialogs: ConnectionChangeDialogs,
        *,
        before_apply: Callable[[], None] | None = None,
    ) -> bool | None:
        """Apply one proposal to the current step. Return None if blocked or declined, False if unchanged."""
        change = self.preview_connection_change(components)
        if change is not None and not self._confirm_connection_change(change, dialogs):
            return None
        # The snapshot in the preview belongs to the old port, before the rebuild renames its rows.
        disable = self._confirm_old_serial_protocol(change, dialogs)
        if before_apply is not None:
            before_apply()
        if not self.update_vehicle_components(components):
            return False

        errors, infos = self.rebuild_current_step_parameters()
        for title, message in errors:
            dialogs.show_error(title, message)
        for title, message in infos:
            dialogs.show_info(title, message)
        if (
            change is not None
            and change.previous_serial is not None
            and disable is not None
            and not self.retire_serial_protocol(change.old, change.previous_serial.protocol, disable=disable)
        ):
            dialogs.show_warning(_("Serial port unchanged"), _("Could not change {port}_PROTOCOL.").format(port=change.old))
        for title, message in self.new_final_row_infos():
            dialogs.show_info(title, message)
        return True

    @staticmethod
    def _confirm_connection_change(change: ConnectionChange, dialogs: ConnectionChangeDialogs) -> bool:
        """Ask before a connection change renames parameters; False cancels the change."""
        if not change.old and change.will_rename:
            dialogs.show_warning(
                _("Connection change unavailable"),
                _("The previous connection is not configured. Set it before changing the connection."),
            )
            return False
        if change.conflicts:
            details = "\n".join(f"{source} → {target}" for source, target in change.conflicts)
            message = _(
                "Destination parameters already exist. Resolve them before changing the connection:\n\n{details}"
            ).format(details=details)
            if change.has_pending_deletion_conflict:
                message += "\n\n" + _("Save the pending parameter deletions before changing the connection.")
            dialogs.show_warning(
                _("Connection parameter conflict"),
                message,
            )
            return False
        return not change.will_rename or dialogs.ask_yesno(
            _("Change connection?"),
            _("Change connection from {old} to {new} and rename its parameters?\n\nNo cancels the connection change.").format(
                old=change.old, new=change.new
            ),
        )

    @staticmethod
    def _confirm_old_serial_protocol(change: ConnectionChange | None, dialogs: ConnectionChangeDialogs) -> bool | None:
        """Ask whether to disable the old serial port when its protocol can be changed."""
        if change is None or change.previous_serial is None:
            return None
        port = change.old
        previous = change.previous_serial
        if not previous.can_disable:
            dialogs.show_warning(
                _("Serial port unchanged"),
                _("Cannot disable {port}_PROTOCOL: it is unavailable, read-only, or not verified.").format(port=port),
            )
            return None
        return dialogs.ask_yesno(
            _("Disable previous serial port?"),
            _(
                "Set {port}_PROTOCOL to -1 (disabled)?\n\nYes stages the change for upload. No keeps the existing assignment."
            ).format(port=port),
        )

    def preview_connection_change(self, components: dict) -> ConnectionChange | None:
        """Describe the effects of changing this step's connection before asking the user."""
        expression = self._current_rename_connection_expression()
        fs_data = self._local_filesystem.vehicle_components_fs.data
        if expression is None or not fs_data:
            return None
        ports = ConfigurationStepProcessor.evaluate_connection_change(
            expression, self._config_step_processor.variables, fs_data.get("Components", {}), components
        )
        if ports is None:
            return None
        old, new = ports
        if self._is_unset(old) and self._is_unset(new):
            return None
        # Reconnection may have changed a known protocol without rebuilding the rows.
        if self._is_unset(old) and self._is_rangefinder_step():
            self._remember_step_connection()
        restore_protocol = self._will_restore_serial_protocol(old, new)
        if self._is_unset(old) and self._unset_component_port != new:
            old = self._unset_component_port or old
        previous_protocol = self.serial_protocol_snapshot(old)
        previous_serial = (
            PreviousSerialPort(previous_protocol, self.can_disable_serial_protocol(old))
            if previous_protocol is not None
            else None
        )
        will_rename = restore_protocol or bool(self._connection_renames)
        conflicts = []
        if self._config_step_processor.allows_connection_rename(self.get_current_component(), new):
            file_plan = self._plan_file_connection_renames(new)
            will_rename = will_rename or bool(file_plan.renames)
            conflicts = self._connection_change_conflicts(old, new, file_plan.conflicts)
        return ConnectionChange(
            old,
            new,
            will_rename,
            tuple(conflicts),
            previous_serial,
            has_pending_deletion_conflict=any(self._is_pending_saved_deletion(target) for _, target in conflicts),
        )

    def _plan_file_connection_renames(self, new: str) -> ConnectionRenamePlan:
        serial_source, keep_source_protocol = self._connection_rename_source()
        return self._config_step_processor.plan_file_connection_renames(
            self._local_filesystem.file_parameters.get(self.current_file, ParDict()),
            new,
            serial_source=serial_source,
            keep_source_protocol=keep_source_protocol,
            reserved_destinations=self._explicitly_added_parameter_names(),
        )

    def _is_pending_saved_deletion(self, name: str) -> bool:
        return self._staged_edits.is_deleted(name) and name in self._local_filesystem.file_parameters.get(
            self.current_file, ParDict()
        )

    def _connection_change_conflicts(self, old: str, new: str, file_conflicts: list[tuple[str, str]]) -> list[tuple[str, str]]:
        """List the (source, target) renames that would land on a parameter already in the current step."""
        reselected_protocol = f"{new}_PROTOCOL"
        active_protocol = (
            self._serial_detour.protocol if self._serial_detour is not None else self._active_serial_protocol(old)
        )
        names = dict.fromkeys(self.current_step_parameters)
        reactivating_protocol = self._can_reactivate_retired_serial_protocol(
            reselected_protocol
        ) or self._can_reactivate_saved_serial_protocol(new, active_protocol)
        if reactivating_protocol:
            names.pop(reselected_protocol, None)
        source = self._serial_detour.file_port if self._serial_detour is not None else old
        conflicts = ConfigurationStepProcessor.connection_rename_conflicts(names, source, new)
        if (
            self._serial_detour is not None
            and self._serial_detour.protocol is not None
            and ConfigurationStepProcessor.is_serial_port(new)
        ):
            previous_protocol = f"{self._serial_detour.port}_PROTOCOL"
            conflicts = [pair for pair in conflicts if pair[1] != reselected_protocol]
            if previous_protocol != reselected_protocol and (
                reselected_protocol in names or self._is_pending_saved_deletion(reselected_protocol)
            ):
                conflicts.append((previous_protocol, reselected_protocol))
        # A saved destination can block a rename even when it is hidden from the table.
        saved_conflicts = (
            (self._connection_renames.get(source, source), target)
            for source, target in file_conflicts
            if target != reselected_protocol or not reactivating_protocol
        )
        return list(dict.fromkeys((*conflicts, *saved_conflicts)))

    def serial_protocol_snapshot(self, port: str) -> Par | None:
        """Copy the value and reason of a serial port's protocol row, which a connection change may remove."""
        if not ConfigurationStepProcessor.is_serial_port(port):
            return None
        param = self.current_step_parameters.get(f"{port}_PROTOCOL")
        return None if param is None else Par(param.get_new_value(), param.change_reason_for_file)

    def _active_serial_protocol(self, connection: str) -> Par | None:
        """Copy the protocol that a move takes along, which the rangefinder can have left on its last serial port."""
        if self._is_rangefinder_step() and not ConfigurationStepProcessor.is_serial_port(connection):
            connection = self._rangefinder_port_in_file()
        return self.serial_protocol_snapshot(connection)

    def can_disable_serial_protocol(self, port: str) -> bool:
        """Whether the port's protocol parameter is writable and known to the firmware, the docs or the step."""
        return ConfigurationStepProcessor.can_disable_serial_protocol(
            port,
            self._local_filesystem.doc_dict,
            self.fc_parameters,
            fc_link_connected=self.is_fc_link_connected,
            row_exists=f"{port}_PROTOCOL" in self.current_step_parameters,
        )

    def update_vehicle_components(self, components: dict) -> bool:
        """
        Sync component data in place and report whether its values changed.

        The update **must** be done in-place on the existing ``data["Components"]`` dict
        object.  ``_config_step_processor.variables["vehicle_components"]`` holds a
        direct reference to that object (assigned once by ``get_eval_variables()``).
        Replacing it with a new dict object would leave the evaluator pointing at the
        old, stale dict and silently break derived-parameter expressions.
        """
        fs_data = self._local_filesystem.vehicle_components_fs.data
        if fs_data is None:
            return False
        if "Components" in fs_data:
            # Verify that the evaluator's reference is the same object we are updating.
            # Only check when the variable is already populated; before first load it is absent.
            evaluator_ref = self._config_step_processor.variables.get("vehicle_components")
            if evaluator_ref is not None and fs_data["Components"] is not evaluator_ref:
                # The evaluator is pointing at a different dict object than the one we are about to
                # update, so an in-place update would not be seen by derived-parameter expressions.
                # This is an internal invariant violation; log it and fall back to re-pointing the
                # evaluator at the live object rather than crashing the GUI event loop.
                logging_error(_("vehicle_components evaluator reference is stale; re-syncing to the live object"))
                self._config_step_processor.variables["vehicle_components"] = fs_data["Components"]
            if fs_data["Components"] == components:
                return False
            fs_data["Components"].clear()
            # Sharing the editor's nested dicts would hide its next change.
            fs_data["Components"].update(deepcopy(components))
        else:
            fs_data["Components"] = deepcopy(components)
        return True

    def save_vehicle_components(self) -> tuple[bool, str]:
        """Save the vehicle components data to disk."""
        data = self._local_filesystem.vehicle_components_fs.data
        if data is None:
            return True, _("No vehicle component data loaded; save aborted.")
        return self._local_filesystem.save_vehicle_components_json_data(data, self._local_filesystem.vehicle_dir)

    def get_instructions_popup(self, filename: str) -> dict | None:
        """Get the optional instructions popup data for a given configuration step."""
        return self._local_filesystem.get_instructions_popup(filename)

    def create_plugin_data_model(self, plugin_name: str) -> object | None:
        """
        Create and return a data model for the specified plugin.

        Args:
            plugin_name: The name of the plugin to create a data model for

        Returns:
            The data model instance, or None if this plugin requires an FC connection that is unavailable.

        Raises:
            ValueError when plugin name is unknown/unsupported

        """
        if not plugin_factory.is_registered(plugin_name):
            raise ValueError(
                _("data_model_parameter_editor: Unsupported plugin name: {plugin_name}").format(plugin_name=plugin_name)
            )
        if plugin_factory.requires_flight_controller(plugin_name) and not self.is_fc_connected:
            return None
        model = plugin_factory.create_model(
            plugin_name,
            PluginModelContext(self._flight_controller, self._local_filesystem, self),
        )
        if model is None:
            raise ValueError(
                _("data_model_parameter_editor: Plugin has no data model factory: {plugin_name}").format(
                    plugin_name=plugin_name
                )
            )
        return model

    # plugin API end
