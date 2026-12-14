"""
Data model for vehicle project opening.

This file contains the business logic for opening existing vehicle configurations,
separated from the GUI layer.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2024-2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

from json import load as json_load
from pathlib import Path
from typing import TYPE_CHECKING
from xml.etree.ElementTree import ParseError

from ardupilot_methodic_configurator import _
from ardupilot_methodic_configurator.backend_filesystem import LocalFilesystem, validate_project_vehicle_type
from ardupilot_methodic_configurator.backend_filesystem_migration import migrate_vehicle_project_if_needed
from ardupilot_methodic_configurator.backend_filesystem_vehicle_components import canonical_vehicle_type
from ardupilot_methodic_configurator.data_model_flightcontroller_info import vehicle_type_for_project_validation

if TYPE_CHECKING:
    from ardupilot_methodic_configurator.backend_flightcontroller import FlightController


class VehicleProjectOpenError(Exception):
    """Exception raised when opening a vehicle project fails."""

    def __init__(self, title: str, message: str) -> None:
        """
        Initialize the exception.

        Args:
            title: Short title for the error (e.g., "No Last Vehicle Directory Found", "Invalid Vehicle Directory")
            message: Detailed human-readable error message

        """
        super().__init__(message)
        self.title = title
        self.message = message


class VehicleProjectNotFoundError(VehicleProjectOpenError):
    """The directory does not contain a vehicle project to open."""


class VehicleProjectOpener:
    """Validate, migrate, and load an existing project before making it active."""

    def __init__(
        self,
        local_filesystem: LocalFilesystem,
        flight_controller: "FlightController | None" = None,
        *,
        fallback_vehicle_type: str = "",
    ) -> None:
        self.local_filesystem = local_filesystem
        self._flight_controller = flight_controller
        self._fallback_vehicle_type = canonical_vehicle_type(fallback_vehicle_type)

    def open_last_vehicle_directory(self, last_vehicle_dir: str) -> str:
        """Open a recent project, or report that there is no recent directory."""
        if not last_vehicle_dir:
            raise VehicleProjectNotFoundError(
                _("No Last Vehicle Directory Found"),
                _("No last opened vehicle configuration directory was found.\nPlease select a directory manually."),
            )
        return self.open_vehicle_directory(last_vehicle_dir)

    def open_vehicle_directory(self, vehicle_dir: str, *, fallback_vehicle_type: str = "") -> str:
        """Open a project without replacing the active state if loading fails."""
        try:
            controller = self._flight_controller
            connected_type = (
                vehicle_type_for_project_validation(controller.info, controller.fc_parameters)
                if controller is not None and controller.master is not None
                else ""
            )
            project_type = validate_project_vehicle_type(vehicle_dir, connected_type)
            connected_type = canonical_vehicle_type(connected_type)
        except (OSError, ValueError) as error:
            raise VehicleProjectOpenError(_("Incompatible vehicle project"), str(error)) from error

        try:
            has_step_files = self._validate_directory(vehicle_dir)
            fallback_type = canonical_vehicle_type(fallback_vehicle_type) or self._fallback_vehicle_type
            # A heartbeat cannot distinguish a coaxial Copter from a traditional Heli.
            if {connected_type, fallback_type} == {"ArduCopter", "Heli"}:
                connected_type = fallback_type
            vehicle_type = project_type or connected_type or fallback_type
            # Migration can restore missing steps and must precede parameter loading.
            migrate_vehicle_project_if_needed(
                vehicle_dir, fallback_vehicle_type=vehicle_type, require_step_files=not has_step_files
            )
            loaded = self.local_filesystem.load_vehicle_project(vehicle_dir, vehicle_type)
        except (OSError, ValueError, ParseError, SystemExit) as error:
            raise VehicleProjectOpenError(
                _("Fatal error reading parameter files"), _("Fatal error reading parameter files: {exp}").format(exp=error)
            ) from error
        if not loaded:
            raise VehicleProjectNotFoundError(
                _("No parameter files found"),
                _("No intermediate parameter files found in the selected directory: {vehicle_dir}").format(
                    vehicle_dir=vehicle_dir
                ),
            )
        return vehicle_dir

    def _validate_directory(self, vehicle_dir: str) -> bool:
        """Validate the project before migration and return whether it already has steps."""
        filename = self.local_filesystem.vehicle_components_fs.json_filename
        if not vehicle_dir or not (Path(vehicle_dir) / filename).is_file():
            error_msg = _("Selected directory must contain a {filename} file.").format(filename=filename)
            raise VehicleProjectNotFoundError(_("Invalid Vehicle Directory Selected"), error_msg)

        has_step_files = self.local_filesystem.vehicle_configuration_files_exist(vehicle_dir)
        if not has_step_files:
            with (Path(vehicle_dir) / filename).open(encoding="utf-8-sig") as file:
                data = json_load(file)
            if not isinstance(data, dict):
                message = _("Invalid vehicle_components.json: expected a JSON object containing '{key}'.")
                raise VehicleProjectNotFoundError(_("Invalid Vehicle Directory Selected"), message.format(key="Components"))
            # Legacy files can omit the format version; migration fills it in.
            data.setdefault("Format version", 0)
            valid, message = self.local_filesystem.validate_vehicle_components(data)
            if not valid:
                raise VehicleProjectNotFoundError(_("Invalid Vehicle Directory Selected"), message)

        if self.local_filesystem.is_read_only_template(vehicle_dir):
            raise VehicleProjectOpenError(
                _("Invalid Vehicle Directory Selected"),
                _(
                    "Please do not edit the files provided 'vehicle_templates' directory\n"
                    "as those are used as a template for new vehicles"
                ),
            )
        return has_step_files
