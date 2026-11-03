"""
Data model factory/container for vehicle project operations.

This file contains the unified interface for all vehicle project operations,
acting as a facade that coordinates between different data models and provides
a single point of contact for the frontend layer.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2024-2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

from collections.abc import Callable
from logging import warning as logging_warning
from pathlib import Path
from shutil import rmtree as shutil_rmtree
from typing import TYPE_CHECKING, Optional

from ardupilot_methodic_configurator import _
from ardupilot_methodic_configurator.backend_filesystem import LocalFilesystem, validate_project_vehicle_type
from ardupilot_methodic_configurator.data_model_flightcontroller_info import vehicle_type_for_project_validation
from ardupilot_methodic_configurator.data_model_par_dict import ParamFileError, ParDict, is_within_tolerance
from ardupilot_methodic_configurator.data_model_vehicle_components import ComponentDataModel
from ardupilot_methodic_configurator.data_model_vehicle_components_json_schema import VehicleComponentsJsonSchema
from ardupilot_methodic_configurator.data_model_vehicle_project_creator import (
    NewVehicleProjectSettings,
    VehicleProjectCreationError,
    VehicleProjectCreator,
)
from ardupilot_methodic_configurator.data_model_vehicle_project_opener import VehicleProjectOpener, VehicleProjectOpenError

if TYPE_CHECKING:
    from ardupilot_methodic_configurator.backend_flightcontroller import FlightController


# AMC's template metadata uses ``Rover`` while ArduPilot logs report ``ArduRover``.
# Normalize the log type into the vocabulary used by AMC templates before comparing
# the two. Heli is intentionally handled as a separate compatibility case below: heli
# firmware reports ``ArduCopter``, but ``Heli`` remains the template label.
_FIRMWARE_TYPE_TO_TEMPLATE_TYPE = {"ArduRover": "Rover"}
_TEMPLATE_FIRMWARE_TYPE_EQUIVALENCES = {("Heli", "ArduCopter")}


def _types_match(template_type: str, firmware_type: str) -> bool:
    """Return whether a template label represents the firmware type from a log."""
    normalized_firmware_type = _FIRMWARE_TYPE_TO_TEMPLATE_TYPE.get(firmware_type, firmware_type)
    return template_type == normalized_firmware_type or (template_type, firmware_type) in _TEMPLATE_FIRMWARE_TYPE_EQUIVALENCES


class VehicleProjectManager:  # pylint: disable=too-many-public-methods
    """
    Factory/Container for vehicle project operations.

    This class provides a unified interface for all vehicle project operations,
    coordinating between different data models and abstracting backend details
    from the frontend layer.
    """

    def __init__(self, local_filesystem: LocalFilesystem, flight_controller: Optional["FlightController"] = None) -> None:
        """
        Initialize the project manager.

        Args:
            local_filesystem: The filesystem interface for file operations
            flight_controller: Optional flight controller interface

        """
        self._local_filesystem = local_filesystem
        self._flight_controller = flight_controller
        self._creator = VehicleProjectCreator(local_filesystem)
        self._opener = VehicleProjectOpener(local_filesystem)
        self._settings: NewVehicleProjectSettings | None = None  # It will be set if a new project is created successfully
        self.configuration_template: str = ""  # It will be set if a new project is created successfully

    def _persist_imported_component_data(self, current_params: ParDict, settings: NewVehicleProjectSettings) -> None:
        """Persist component values inferred from an imported FC or log before opening the GUI."""
        if not settings.infer_comp_specs_and_conn_from_fc_params:
            return

        components_fs = getattr(self._local_filesystem, "vehicle_components_fs", None)
        raw_data = getattr(components_fs, "data", None)
        # Lightweight filesystem doubles do not have loaded component data.
        if not isinstance(raw_data, dict):
            return
        schema_data = self._local_filesystem.load_schema()
        if not isinstance(schema_data, dict):
            return

        fc_parameters = {name: parameter.value for name, parameter in current_params.items()}
        schema = VehicleComponentsJsonSchema(schema_data)
        component_model = ComponentDataModel(raw_data, schema.get_all_value_datatypes(), schema)
        component_model.post_init(
            self._local_filesystem.doc_dict,
            fc_parameters,
            self._local_filesystem.file_parameters,
        )
        component_model.process_fc_parameters(fc_parameters, self._local_filesystem.doc_dict)

        save_error, error_message = component_model.save_to_filesystem(self._local_filesystem)
        if save_error:
            raise OSError(error_message)

    # Directory and path operations
    def get_fc_default_template_dir(self) -> str:
        """
        Get the default template directory derived from the connected FC's vehicle type and firmware version.

        If a flight controller is connected and its vehicle type and firmware version are known,
        this returns the path to the matching empty template (e.g. ArduCopter/empty_4.6.x).
        Falls back to the recently used template directory if the FC-derived path does not exist.

        Returns:
            Path to the best matching template directory

        """
        if self._flight_controller is not None and self.is_flight_controller_connected():
            vehicle_type = self._flight_controller.info.vehicle_type
            fw_version = self._flight_controller.info.flight_sw_version  # e.g. "4.6.0"
            if vehicle_type and fw_version:
                parts = fw_version.split(".")
                if len(parts) >= 2:
                    try:
                        major, minor = int(parts[0]), int(parts[1])
                        template_name = f"empty_{major}.{minor}.x"
                        candidate = Path(LocalFilesystem.get_templates_base_dir()) / vehicle_type / template_name
                        if candidate.is_dir():
                            return str(candidate)
                    except ValueError:
                        pass
        template_dir, _nbd, _vd = self.get_recently_used_dirs()
        return template_dir

    def get_recently_used_dirs(self) -> tuple[str, str, str]:
        """
        Get the recently used template, base, and vehicle directories.

        Returns:
            Tuple of (template_dir, new_base_dir, vehicle_dir)

        """
        return LocalFilesystem.get_recently_used_dirs()

    def get_recent_vehicle_dirs(self) -> list[str]:
        """
        Get the list of recently opened vehicle directories.

        Returns:
            List of recent vehicle directory paths, ordered from most recent to oldest.
            Returns empty list if no history exists.

        """
        return LocalFilesystem.get_recent_vehicle_dirs()

    def get_current_working_directory(self) -> str:
        """
        Get the current working directory.

        Returns:
            Current working directory path

        """
        return LocalFilesystem.getcwd()

    def get_directory_name_from_path(self, path: str) -> str:
        """
        Extract directory name from full path.

        Args:
            path: Full path to extract directory name from

        Returns:
            Directory name

        """
        return LocalFilesystem.get_directory_name_from_full_path(path)

    def directory_exists(self, directory_path: str) -> bool:
        """
        Check if a directory exists.

        Args:
            directory_path: Path to check

        Returns:
            True if directory exists, False otherwise

        """
        return LocalFilesystem.directory_exists(directory_path)

    def valid_directory_name(self, name: str) -> bool:
        """
        Check if a directory name is valid.

        Args:
            name: Directory name to validate

        Returns:
            True if valid, False otherwise

        """
        return LocalFilesystem.valid_directory_name(name)

    # Vehicle project creation operations
    def create_new_vehicle_from_template(
        self,
        template_dir: str,
        new_base_dir: str,
        new_vehicle_name: str,
        settings: NewVehicleProjectSettings,
    ) -> str:
        """
        Create a new vehicle configuration directory from a template.

        Args:
            template_dir: Path to the template directory
            new_base_dir: Base directory where the new vehicle directory will be created
            new_vehicle_name: Name for the new vehicle directory
            settings: Configuration settings for the new project

        Returns:
            The path to the newly created vehicle directory

        Raises:
            VehicleProjectCreationError: If creation fails for any reason

        """
        fc_connected = self.is_flight_controller_connected()
        # The filesystem holds the defaults downloaded from the connected FC.
        # Preserve them before opening the newly copied template, whose
        # re_init() would otherwise replace them with template defaults.
        fc_default_params = self._local_filesystem.param_default_dict.deep_copy() if settings.use_fc_params is True else None
        new_path = self._creator.create_new_vehicle_from_template(
            template_dir, new_base_dir, new_vehicle_name, settings, fc_connected, self.fc_parameters()
        )
        if new_path:
            try:
                if fc_default_params:
                    self._local_filesystem.re_init(new_path, self._local_filesystem.vehicle_type)
                    self._local_filesystem.write_param_default_values_to_file(fc_default_params)
                self._settings = settings
                self.configuration_template = self.get_directory_name_from_path(template_dir)
                # History updates belong in the manager/facade layer so they are
                # performed consistently for both project creation and opening.
                self.store_recently_used_template_dirs(template_dir, new_base_dir)
                self.open_vehicle_directory(new_path)
            except (OSError, ParamFileError, ValueError, TypeError, SystemExit) as exc:
                raise VehicleProjectCreationError(
                    _("Vehicle project creation"),
                    _("Could not finish creating the vehicle project: {error}").format(error=exc),
                ) from exc
        return new_path

    def create_new_vehicle_from_flight_controller(self, new_base_dir: str, new_vehicle_name: str) -> str:
        """Create a vehicle project from the connected flight controller's configuration."""
        if not self.is_flight_controller_connected():
            raise VehicleProjectCreationError(
                _("Flight controller"),
                _("Cannot create a vehicle project: no flight controller is connected."),
            )

        fc_parameters = self.fc_parameters()
        if fc_parameters is None or not NewVehicleProjectSettings.has_fc_parameters(fc_parameters):
            raise VehicleProjectCreationError(
                _("Flight controller"),
                _("Cannot create a vehicle project: no flight controller parameters are available."),
            )

        template_dir = self._get_fc_template_dir_for_project_creation()

        settings = NewVehicleProjectSettings(
            infer_comp_specs_and_conn_from_fc_params=True,
            use_fc_params=True,
        )
        new_path = self._creator.create_new_vehicle_from_template(
            template_dir,
            new_base_dir,
            new_vehicle_name,
            settings,
            fc_connected=True,
            fc_parameters=fc_parameters,
        )

        flight_controller = self._flight_controller
        if flight_controller is None:  # pragma: no cover - guarded by the connection check above
            raise VehicleProjectCreationError(
                _("Flight controller"),
                _("Cannot create a vehicle project: no flight controller is connected."),
            )
        fc_info = flight_controller.info
        vehicle_type = fc_info.vehicle_type
        fw_version = fc_info.flight_sw_version
        try:
            self._complete_imported_vehicle_project_creation(
                template_dir,
                new_base_dir,
                settings,
                new_path,
                vehicle_type,
                fw_version,
                ParDict.from_fc_parameters(fc_parameters),
                import_source="flight_controller",
            )
        except (OSError, ParamFileError, ValueError, TypeError, SystemExit) as exc:
            raise VehicleProjectCreationError(
                _("Vehicle project creation"),
                _("Could not finish creating the vehicle project: {error}").format(error=exc),
            ) from exc
        return new_path

    def _get_fc_template_dir_for_project_creation(self) -> str:
        """Resolve the exact empty template matching the connected FC firmware."""
        if self._flight_controller is None:  # pragma: no cover - guarded by the public method
            raise VehicleProjectCreationError(
                _("Flight controller"),
                _("Cannot create a vehicle project: no flight controller is connected."),
            )

        fc_info = getattr(self._flight_controller, "info", None)
        vehicle_type = getattr(fc_info, "vehicle_type", "")
        firmware_version = getattr(fc_info, "flight_sw_version", "")
        version_parts = firmware_version.split(".") if isinstance(firmware_version, str) else []
        if not isinstance(vehicle_type, str) or not vehicle_type or len(version_parts) < 2:
            raise VehicleProjectCreationError(
                _("Vehicle template directory"),
                _(
                    "Could not determine the connected flight controller's vehicle type and firmware version "
                    "needed to select an empty template."
                ),
            )

        try:
            major, minor = int(version_parts[0]), int(version_parts[1])
        except ValueError as exc:
            raise VehicleProjectCreationError(
                _("Vehicle template directory"),
                _(
                    "Could not determine the connected flight controller's vehicle type and firmware version "
                    "needed to select an empty template."
                ),
            ) from exc

        try:
            return self._creator.template_dir_for_bin_import(vehicle_type, major, minor)
        except VehicleProjectCreationError as exc:
            raise VehicleProjectCreationError(
                _("Vehicle template directory"),
                _(
                    "Could not find an empty vehicle template matching the connected flight controller's "
                    "vehicle type and firmware version.\n"
                )
                + exc.message,
            ) from exc

    def _complete_imported_vehicle_project_creation(  # pylint: disable=too-many-arguments,too-many-positional-arguments
        self,
        template_dir: str,
        new_base_dir: str,
        settings: NewVehicleProjectSettings,
        new_path: str,
        vehicle_type: str,
        fw_version: str,
        current_params: ParDict,
        default_params: ParDict | None = None,
        import_source: str = "bin_log",
    ) -> str:
        """Persist imported project metadata, any remaining parameters, and manager state."""
        # Capture the source defaults before re_init() points the filesystem at the
        # destination. The destination currently contains the template's defaults,
        # which would otherwise become the baseline for FC project creation.
        if default_params is None:
            default_params = self._local_filesystem.param_default_dict.deep_copy()

        # Point the filesystem at the new vehicle before reading or writing files. Set the
        # firmware first so re_init() does not replace it with the template's placeholder.
        self._local_filesystem.fw_version = fw_version
        self._local_filesystem.re_init(new_path, vehicle_type)
        self._local_filesystem.set_fc_fw_version_and_type_in_components_json(fw_version, vehicle_type, new_path)

        if default_params is not None:
            self._local_filesystem.write_param_default_values_to_file(default_params)

        compounded_step_params, _first_config_step = self._local_filesystem.compound_params(skip_default=True)
        baseline_params = default_params.deep_copy()
        baseline_params.update(compounded_step_params)
        imported_params = current_params.get_missing_or_different(baseline_params, is_within_tolerance)
        if imported_params:
            self._local_filesystem.export_to_param(
                imported_params,
                self._creator.next_import_filename(new_path, source=import_source),
                annotate_doc=False,
            )
            self._local_filesystem.re_init(new_path, vehicle_type)

        # Component inference used to happen only in the first GUI instance. If
        # that instance crashed during Tk rendering, reopening the project loaded
        # the untouched template values instead of the connected FC values. Save
        # the inferred component model as part of project creation so the project
        # is self-consistent before the editor is shown.
        self._persist_imported_component_data(current_params, settings)

        self.open_vehicle_directory(new_path)
        self._settings = settings
        self.configuration_template = self.get_directory_name_from_path(template_dir)
        self.store_recently_used_template_dirs(template_dir, new_base_dir)
        return new_path

    def create_new_vehicle_from_bin_log(  # noqa: PLR0915 # pylint: disable=too-many-branches,too-many-locals,too-many-statements
        self,
        bin_file: str,
        progress_callback: Callable[[int, int], None] | None = None,
        template_dir: str | None = None,
        vehicle_dir: str | None = None,
        expected_vehicle_type: str | None = None,
    ) -> str:
        """
        Create a new vehicle configuration directory from an ArduPilot .bin log file.

        The vehicle type and firmware version are extracted from the .bin file itself.
        Unless a template directory is supplied, the project is based on the matching
        empty_{major}.{minor}.x template. It uses the extracted current parameter values
        for template substitution, replaces the template's 00_default.param with the
        extracted defaults snapshot, and exports any remaining parameters missing from the
        AMC files into a final import file.

        Args:
            bin_file: Path to the ArduPilot .bin log file

            progress_callback: Optional callback receiving parsing progress as (current, total)

            template_dir: Optional template directory override. If omitted, use the
                empty template matching the firmware extracted from the log.

            vehicle_dir: Optional complete destination directory for the new project.
                If omitted, use the default vehicles directory and the log filename stem.

            expected_vehicle_type: Optional vehicle type explicitly selected by the user.
                When supplied, it must match both the firmware reported by the log and
                the selected template metadata.

        Returns:
            The created vehicle directory path

        Raises:
            VehicleProjectCreationError: If creation, extraction, or template lookup fails

        """
        destination: Path | None = None
        if vehicle_dir:
            destination = Path(vehicle_dir).expanduser()
            if not destination.name or destination.name in {".", ".."}:
                raise VehicleProjectCreationError(
                    _(".bin log import"),
                    _("--vehicle-dir must be the complete destination project directory."),
                )

        firmware_info, default_params, current_params = self._creator.extract_bin_log_data(
            bin_file, progress_callback=progress_callback
        )
        firmware_vehicle_type = firmware_info[0]
        vehicle_type = _FIRMWARE_TYPE_TO_TEMPLATE_TYPE.get(firmware_vehicle_type, firmware_vehicle_type)
        expected_template_type = ""
        if expected_vehicle_type:
            expected_template_type = _FIRMWARE_TYPE_TO_TEMPLATE_TYPE.get(expected_vehicle_type, expected_vehicle_type)
            if not _types_match(expected_template_type, firmware_vehicle_type):
                raise VehicleProjectCreationError(
                    _(".bin log import"),
                    _(
                        "The requested vehicle type %(expected_vehicle_type)s does not match the .bin log firmware type "
                        "%(firmware_vehicle_type)s."
                    )
                    % {
                        "expected_vehicle_type": expected_template_type,
                        "firmware_vehicle_type": firmware_vehicle_type,
                    },
                )
        fw_version = f"{firmware_info[1]}.{firmware_info[2]}.{firmware_info[3]}"
        if template_dir is None:
            template_dir = self._creator.template_dir_for_bin_import(vehicle_type, firmware_info[1], firmware_info[2])
            if expected_template_type:
                vehicle_type = expected_template_type
        else:
            template_vehicle_type = self._creator.vehicle_type_from_template(template_dir)
            template_mismatches_log = template_vehicle_type and not _types_match(template_vehicle_type, firmware_vehicle_type)
            if expected_vehicle_type and template_mismatches_log:
                raise VehicleProjectCreationError(
                    _(".bin log import"),
                    _(
                        "The selected template %(template_dir)s is for %(template_vehicle_type)s, "
                        "but the requested vehicle type is %(expected_vehicle_type)s."
                    )
                    % {
                        "template_dir": template_dir,
                        "template_vehicle_type": template_vehicle_type,
                        "expected_vehicle_type": expected_template_type,
                    },
                )
            types_match = _types_match(template_vehicle_type, firmware_vehicle_type)
            if expected_template_type:
                template_is_specialization = (
                    template_vehicle_type
                    and (
                        template_vehicle_type,
                        firmware_vehicle_type,
                    )
                    in _TEMPLATE_FIRMWARE_TYPE_EQUIVALENCES
                )
                vehicle_type = template_vehicle_type if template_is_specialization else expected_template_type
            elif types_match and template_vehicle_type:
                vehicle_type = template_vehicle_type
            if template_vehicle_type and not types_match:
                logging_warning(
                    _(
                        "The selected template %(template_dir)s is for %(template_vehicle_type)s, "
                        "but the .bin log is for %(vehicle_type)s. Continuing with the explicit template override."
                    ),
                    {
                        "template_dir": template_dir,
                        "template_vehicle_type": template_vehicle_type,
                        "vehicle_type": vehicle_type,
                    },
                )
        fc_parameters = {name: param.value for name, param in current_params.items()}
        settings = NewVehicleProjectSettings(
            blank_change_reason=True,
            infer_comp_specs_and_conn_from_fc_params=True,
            use_fc_params=True,
        )

        if destination is not None:
            new_base_dir = str(destination.parent)
            new_vehicle_name = destination.name
        else:
            new_base_dir = str(LocalFilesystem.get_vehicles_default_dir())
            new_vehicle_name = self._creator.vehicle_name_from_bin_log(bin_file)
        new_path: str | None = None
        try:
            new_path = self._creator.create_new_vehicle_from_template(
                template_dir,
                new_base_dir,
                new_vehicle_name,
                settings,
                fc_connected=False,
                fc_parameters=fc_parameters,
            )
            self._complete_imported_vehicle_project_creation(
                template_dir,
                new_base_dir,
                settings,
                new_path,
                vehicle_type,
                fw_version,
                current_params,
                default_params,
            )
        except VehicleProjectCreationError:
            if new_path is not None:
                shutil_rmtree(new_path, ignore_errors=True)
            raise
        except (Exception, SystemExit) as exc:
            if new_path is not None:
                shutil_rmtree(new_path, ignore_errors=True)
            raise VehicleProjectCreationError(
                _("Vehicle project creation"),
                _("Could not finish creating the vehicle project: {error}").format(error=exc),
            ) from exc

        if self._flight_controller is not None:
            self._flight_controller.fc_parameters = fc_parameters
        return new_path

    # Vehicle project opening operations
    def _validate_connected_vehicle_type(self, vehicle_dir: str) -> None:
        """Check the actual connected controller before the project can be modified."""
        if not self.is_flight_controller_connected() or self._flight_controller is None:
            return
        connected_type = vehicle_type_for_project_validation(
            self._flight_controller.info, self._flight_controller.fc_parameters
        )
        try:
            validate_project_vehicle_type(vehicle_dir, connected_type)
        except (OSError, ValueError) as error:
            raise VehicleProjectOpenError(_("Incompatible vehicle project"), str(error)) from error

    def open_vehicle_directory(self, vehicle_dir: str) -> str:
        """
        Open an existing vehicle configuration directory.

        Args:
            vehicle_dir: Path to the vehicle directory to open

        Returns:
            The opened vehicle directory path

        Raises:
            VehicleProjectOpenError: If opening fails for any reason

        """
        self._validate_connected_vehicle_type(vehicle_dir)
        result = self._opener.open_vehicle_directory(vehicle_dir)
        # update history whenever a directory is opened successfully
        self.store_recently_used_vehicle_dir(result)
        return result

    def open_last_vehicle_directory(self, last_vehicle_dir: str) -> str:
        """
        Open the last used vehicle configuration directory.

        Args:
            last_vehicle_dir: Path to the last vehicle directory

        Returns:
            The opened vehicle directory path

        Raises:
            VehicleProjectOpenError: If opening fails for any reason

        """
        self._validate_connected_vehicle_type(last_vehicle_dir)
        result = self._opener.open_last_vehicle_directory(last_vehicle_dir)
        # update history whenever a directory is opened successfully
        self.store_recently_used_vehicle_dir(result)
        return result

    # Filesystem state management
    def get_vehicle_directory(self) -> str:
        """
        Get the current vehicle directory from the filesystem.

        Returns:
            Current vehicle directory path

        """
        return self._local_filesystem.vehicle_dir

    def store_recently_used_template_dirs(self, template_dir: str, base_dir: str) -> None:
        """
        Store recently used template and base directories.

        Args:
            template_dir: Template directory to store
            base_dir: Base directory to store

        """
        LocalFilesystem.store_recently_used_template_dirs(template_dir, base_dir)

    def store_recently_used_vehicle_dir(self, vehicle_dir: str) -> None:
        """
        Store recently used vehicle directory.

        Args:
            vehicle_dir: Vehicle directory to store

        """
        LocalFilesystem.store_recently_used_vehicle_dir(vehicle_dir)

    @property
    def reset_fc_parameters_to_their_defaults(self) -> bool:
        """Reset FC parameters to their defaults when a project is created."""
        return self._settings is not None and self._settings.reset_fc_parameters_to_their_defaults

    @property
    def is_new_project(self) -> bool:
        """Whether a new project was created during the current startup workflow."""
        return self._settings is not None

    @property
    def blank_component_data(self) -> bool:
        """Whether to create blank component data when a project is created."""
        return self._settings is not None and self._settings.blank_component_data

    @property
    def infer_comp_specs_and_conn_from_fc_params(self) -> bool:
        """Whether to infer component specifications and connections from flight controller parameters."""
        return self._settings is not None and self._settings.infer_comp_specs_and_conn_from_fc_params

    @property
    def use_fc_params(self) -> bool:
        """Whether to use flight controller parameters values instead of template values when creating a project."""
        return self._settings is not None and self._settings.use_fc_params

    # Flight controller operations
    @property
    def flight_controller(self) -> Optional["FlightController"]:
        """Expose the shared controller for embedded flight-controller tools."""
        return self._flight_controller

    def is_flight_controller_connected(self) -> bool:
        """
        Check if a flight controller is currently connected.

        Returns:
            True if flight controller is connected, False otherwise

        """
        return (
            self._flight_controller is not None
            and hasattr(self._flight_controller, "master")
            and self._flight_controller.master is not None
        )

    def fc_parameters(self) -> dict[str, float] | None:
        """
        Return the flight controller's parameter dictionary if available.

        Returns:
            Dictionary of FC parameters if a flight controller is connected or --device=file was used,
            or None if no flight controller is connected or params.param was empty or invalid.

        """
        if self._flight_controller is None:
            return None
        return self._flight_controller.fc_parameters

    def can_open_last_vehicle_directory(self, last_vehicle_dir: str) -> bool:
        """
        Check if the last used vehicle directory can be opened.

        Args:
            last_vehicle_dir: Path to the last vehicle directory

        Returns:
            True if the directory exists and can be opened, False otherwise

        """
        return bool(last_vehicle_dir and self.directory_exists(last_vehicle_dir))

    def get_introduction_message(self) -> str:
        """
        Get the appropriate introduction message based on current project state.

        Returns:
            introduction message

        """
        if self.get_vehicle_directory() == self.get_current_working_directory():
            return _("No intermediate parameter files found\nin current working directory.")
        return _("No intermediate parameter files found\nin the --vehicle-dir specified directory.")

    def get_file_parameters_list(self) -> list[str]:
        """
        Get the list of intermediate parameter files.

        Returns:
            List of intermediate parameter file names

        """
        return list(self._local_filesystem.file_parameters.keys())

    def get_default_vehicle_name(self) -> str:
        """
        Get the default name for a new vehicle directory.

        Returns:
            Default vehicle name

        """
        return _("MyVehicleName")

    def get_vehicle_type(self) -> str:
        """
        Get the vehicle type.

        Returns:
            Vehicle type

        """
        return self._local_filesystem.vehicle_type
