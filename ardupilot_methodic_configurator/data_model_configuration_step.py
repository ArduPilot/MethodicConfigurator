"""
Configuration step data model for parameter processing and domain model creation.

This file contains business logic for processing configuration steps, including parameter
computation, domain model creation, and connection renaming operations.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2024-2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

import json
import re
from base64 import b64decode, b64encode
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from logging import info as logging_info
from logging import warning as logging_warning
from math import isfinite
from typing import TYPE_CHECKING, Any

from ardupilot_methodic_configurator import _
from ardupilot_methodic_configurator.data_model_ardupilot_parameter import ArduPilotParameter
from ardupilot_methodic_configurator.data_model_par_dict import Par, ParDict, is_within_tolerance
from ardupilot_methodic_configurator.data_model_rangefinder import RANGEFINDER_PWM_TYPES, RANGEFINDER_SERIAL_PROTOCOL
from ardupilot_methodic_configurator.data_model_safe_evaluator import (
    ConfigurationStepEvalError,
    safe_evaluate,
)

if TYPE_CHECKING:
    from ardupilot_methodic_configurator.backend_filesystem import LocalFilesystem

_SERIAL_DETOUR_MARKER = " @serial_detour "
_SERIAL_DISABLE_MARKER = " @serial_disabled"
_SERIAL_KEPT_MARKER = " @serial_kept"


@dataclass(frozen=True)
class ConnectionRenamePlan:
    """Proposed moves and the moves blocked by an occupied destination."""

    renames: list[tuple[str, str]]
    conflicts: list[tuple[str, str]]


@dataclass(frozen=True)
class SerialDetour:
    """The last serial assignment and the file port that owns its connection settings."""

    port: str
    file_port: str
    protocol: Par | None

    def storage_parameter(self, parameters: Mapping[str, object]) -> str | None:
        """Find the row that can carry the saved connection information."""
        if self.protocol is not None:
            name = f"{self.port}_PROTOCOL"
            return name if name in parameters else None
        prefixes = ConfigurationStepProcessor.serial_port_prefixes(self.file_port)
        return next((name for name in sorted(parameters) if name.startswith(prefixes)), None)

    def save_to(self, parameters: ParDict) -> None:
        """Store the detour alongside one of its rows in the parameter file."""
        if (name := self.storage_parameter(parameters)) is not None:
            row = parameters[name]
            value, reason = (self.protocol.value, self.protocol.comment) if self.protocol is not None else (None, None)
            data = json.dumps([self.file_port, value, reason]).encode()
            payload = b64encode(data).decode("ascii")
            parameters[name] = Par(row.value, f"{row.comment or ''}{_SERIAL_DETOUR_MARKER}{payload}".lstrip())

    @classmethod
    def load_from(cls, parameters: ParDict) -> "SerialDetour | None":
        """Recover the last assignment from one of its own serial parameter rows."""
        for name, row in parameters.items():
            _comment, detour = cls._read_comment(name, row.comment)
            if detour is not None:
                return detour
        return None

    @classmethod
    def parameter_without_metadata(cls, name: str, row: Par) -> Par:
        """Return the editable parameter with any valid detour metadata removed from its reason."""
        comment, detour = cls._read_comment(name, row.comment)
        return Par(row.value, comment) if detour is not None else row

    @classmethod
    def _read_comment(cls, name: str, comment: str | None) -> tuple[str | None, "SerialDetour | None"]:
        port, _, field = name.partition("_")
        if comment is None:
            return comment, None
        editable_reason, marker, payload = f" {comment}".rpartition(_SERIAL_DETOUR_MARKER)
        if marker:
            try:
                file_port, value, reason = json.loads(b64decode(payload, validate=True))
                if not ConfigurationStepProcessor.is_serial_port(file_port):
                    return comment, None
                if (
                    value is None
                    and reason is None
                    and name.startswith(ConfigurationStepProcessor.serial_port_prefixes(file_port))
                ):
                    return editable_reason[1:], cls(file_port, file_port, None)
                is_serial_protocol = field == "PROTOCOL" and ConfigurationStepProcessor.is_serial_port(port)
                if (
                    is_serial_protocol
                    and isinstance(value, (int, float))
                    and isfinite(value)
                    and (reason is None or isinstance(reason, str))
                ):
                    return editable_reason[1:], cls(port, file_port, Par(float(value), reason))
            except (TypeError, ValueError, OverflowError):
                pass
        return comment, None


def serial_disable_reason(name: str, row: Par) -> str | None:
    """Return the editable reason for an editor-disabled protocol row, if marked."""
    return _reason_before_marker(name, row, _SERIAL_DISABLE_MARKER) if row.value == -1 else None


def serial_kept_reason(name: str, row: Par) -> str | None:
    """Return the editable reason for a protocol row that the user kept when leaving the port, if marked."""
    return _reason_before_marker(name, row, _SERIAL_KEPT_MARKER) if row.value != -1 else None


def _reason_before_marker(name: str, row: Par, marker: str) -> str | None:
    port, _, field = name.partition("_")
    if field != "PROTOCOL" or not ConfigurationStepProcessor.is_serial_port(port):
        return None
    reason = f" {row.comment or ''}"
    return reason[1 : -len(marker)] if reason.endswith(marker) else None


def mark_serial_protocol_disabled(row: Par) -> Par:
    """Serialize an editor disable alongside the editable comment."""
    return Par(row.value, f"{row.comment or ''}{_SERIAL_DISABLE_MARKER}".lstrip())


def mark_serial_protocol_kept(row: Par) -> Par:
    """Serialize that the component left this port without disabling it alongside the editable comment."""
    return Par(row.value, f"{row.comment or ''}{_SERIAL_KEPT_MARKER}".lstrip())


def parameter_without_serial_metadata(name: str, row: Par) -> Par:
    """Strip saved serial editor state from a parameter's visible comment."""
    row = SerialDetour.parameter_without_metadata(name, row)
    reason = serial_disable_reason(name, row)
    if reason is None:
        reason = serial_kept_reason(name, row)
    return row if reason is None else Par(row.value, reason)


def get_auto_importable_parameter_names(
    step_dict: Mapping[str, Any],
    fc_parameters: Mapping[str, float],
    param_default_dict: Mapping[str, Par],
) -> set[str]:
    """Return non-default FC parameters eligible for auto-import into a step."""
    regex_rules = step_dict.get("autoimport_nondefault_regexp", [])
    return {
        param_name
        for param_name, live_value in fc_parameters.items()
        if param_name in param_default_dict
        and any(re.match(pattern, param_name) for pattern in regex_rules)
        and not is_within_tolerance(live_value, param_default_dict[param_name].value)
    }


class ConfigurationStepProcessor:
    """
    Handles configuration step processing operations.

    This class encapsulates the business logic for processing configuration steps,
    including parameter computation, domain model creation, and connection renaming.
    """

    # Bits indicating ExpressLRS in RC_OPTIONS parameter
    # 9: Suppress CRSF mode/rate message for ELRS systems
    # 13: Use 420kbaud for ELRS protocol
    ELRS_RC_OPTIONS_BITS = (9, 13)

    def __init__(self, local_filesystem: "LocalFilesystem") -> None:
        """
        Initialize the configuration step processor.

        Args:
            local_filesystem: The local filesystem instance to work with

        """
        self.local_filesystem = local_filesystem

        # A dictionary that maps variable names to their values
        # These variables are used by the forced_parameters and derived_parameters in configuration_steps_*.json files
        self.variables = self.local_filesystem.get_eval_variables()
        # Ensure transient helper variables are not persisted across steps
        self.variables.pop("fc_parameters", None)
        self.variables.pop("new_connection_prefix", None)

    def process_configuration_step(  # pylint: disable=too-many-locals, too-many-arguments
        self,
        selected_file: str,
        fc_parameters: dict[str, float],
        *,
        serial_source: str = "",
        keep_source_protocol: bool = False,
        reserved_destinations: Iterable[str] = (),
        fc_download_complete: bool = True,
    ) -> tuple[
        dict[str, ArduPilotParameter],
        list[tuple[str, str]],
        list[tuple[str, str]],
        set[str],
        list[tuple[str, str]],
        ParDict,
        set[str],
    ]:
        """
        Process a configuration step including parameter computation and domain model creation.

        Args:
            selected_file: The name of the selected parameter file
            fc_parameters: Dictionary of flight controller parameters
            fc_download_complete: Whether missing names can be filtered out of derived parameters
            serial_source: Serial port that owns the connection settings in the file, if known
            keep_source_protocol: Leave the file port's protocol row in place when moving its other settings
            reserved_destinations: Names reserved by pending additions in the editor

        Returns:
            Tuple containing:
            - Dictionary of ArduPilotParameter domain model objects
            - List of (title, message) tuples for UI error feedback
            - List of (title, message) tuples for UI info feedback
            - Set of parameter names to remove (duplicates from rename operations)
            - List of (old_name, new_name) pairs to rename
            - ParDict of derived parameters to apply to domain model
            - Set of parameter names auto-imported from the flight controller

        """
        ui_errors: list[tuple[str, str]] = []
        ui_infos: list[tuple[str, str]] = []
        duplicates_to_remove: set[str] = set()
        renames_to_apply: list[tuple[str, str]] = []
        derived_params_to_apply: ParDict = ParDict()
        parameters_to_delete: set[str] = set()

        # Process configuration step operations if configuration steps exist
        if self.local_filesystem.configuration_steps and selected_file in self.local_filesystem.configuration_steps:
            variables = self.variables.copy()
            variables["fc_parameters"] = fc_parameters

            # Compute forced parameters (does NOT mutate filesystem.file_parameters)
            forced_error, derived_error = self.local_filesystem.compute_forced_and_derived_parameters(
                selected_file, self.local_filesystem.configuration_steps[selected_file], variables
            )
            if forced_error:
                ui_errors.append((_("Error in forced parameters"), forced_error))

            if derived_error:
                ui_errors.append((_("Error in derived parameters"), derived_error))
            elif selected_file in self.local_filesystem.derived_parameters:
                # A partial live read cannot establish that other parameters are missing.
                for param_name, param in self.local_filesystem.derived_parameters[selected_file].items():
                    if not fc_download_complete or not fc_parameters or param_name in fc_parameters:
                        derived_params_to_apply[param_name] = param

            # Compute deletions first so they can be passed to both compute_add_parameters and _apply_auto_imports,
            # avoiding redundant evaluate calls.
            parameters_to_delete = self.local_filesystem.compute_deletions(
                selected_file, self.local_filesystem.configuration_steps[selected_file], variables
            )

            # Compute add_parameters (does NOT mutate filesystem.file_parameters)
            self.local_filesystem.compute_add_parameters(
                selected_file,
                self.local_filesystem.configuration_steps[selected_file],
                variables,
                existing_params=self.local_filesystem.file_parameters.get(selected_file),
                parameters_to_delete=parameters_to_delete,
            )

            # Populate new_connection_prefix from rename_connection configuration step (per-step scope)
            rename_connection = self.local_filesystem.configuration_steps.get(selected_file, {}).get("rename_connection")
            if rename_connection is not None:
                variables["new_connection_prefix"] = rename_connection
            else:
                variables.pop("new_connection_prefix", None)

            # Calculate connection rename operations (does NOT mutate filesystem.file_parameters)
            rename_ui_infos, duplicates_to_remove, renames_to_apply = self._handle_connection_renaming(
                selected_file,
                variables,
                serial_source=serial_source,
                keep_source_protocol=keep_source_protocol,
                reserved_destinations=reserved_destinations,
            )
            ui_infos.extend(rename_ui_infos)

        # Create domain model parameters
        current_step_parameters = self._create_domain_model_parameters(selected_file, fc_parameters)

        # Apply auto-imports for the current step. The editor uses these names to
        # track parameters that were added to the in-memory model and must be saved.
        autoimported_parameters = self._apply_auto_imports(
            selected_file, fc_parameters, current_step_parameters, parameters_to_delete
        )

        # Check for ExpressLRS and add FLTMODE_CH warning
        if current_step_parameters.get("RC_OPTIONS") is not None or current_step_parameters.get("FLTMODE_CH") is not None:
            rc_options = int(fc_parameters.get("RC_OPTIONS", 32))
            if (rc_options & (1 << self.ELRS_RC_OPTIONS_BITS[0])) or (rc_options & (1 << self.ELRS_RC_OPTIONS_BITS[1])):
                fltmode_ch = fc_parameters.get("FLTMODE_CH", 5)
                if fltmode_ch == 5:
                    ui_infos.append(
                        (
                            _("ExpressLRS Configuration Warning"),
                            _(
                                "FLTMODE_CH must be set to a channel other than 5 (currently set to 5).\n"
                                "Please change FLTMODE_CH to a different channel (e.g., 6, 7, 8, etc.)\n"
                                "to avoid conflicts with the required RC5 arming channel."
                            ),
                        )
                    )

        return (
            current_step_parameters,
            ui_errors,
            ui_infos,
            duplicates_to_remove,
            renames_to_apply,
            derived_params_to_apply,
            autoimported_parameters,
        )

    def rangefinder_pwm_type_warning(self, current_step_parameters: dict[str, ArduPilotParameter]) -> tuple[str, str] | None:
        """
        Warn when a PWM Rangefinder component meets an RNGFND1_TYPE that is not a PWM type.

        PWM covers two RNGFND1_TYPE values, so the step cannot derive the type from the component
        and keeps the value from the file, which may belong to another sensor.
        Call it with the step's final rows, after unsaved edits are restored.
        """
        rangefinder_type = current_step_parameters.get("RNGFND1_TYPE")
        if rangefinder_type is None:
            return None
        if self._rangefinder_connection().get("Protocol") != "PWM":
            return None
        if rangefinder_type.get_new_value() in RANGEFINDER_PWM_TYPES:
            return None
        return (
            _("Rangefinder Configuration Warning"),
            _(
                "The Rangefinder component uses a PWM connection, but RNGFND1_TYPE is not a PWM type.\n"
                "Set RNGFND1_TYPE to 5 (PWM) or 22 (PWM) to match your sensor."
            ),
        )

    def rangefinder_port_order_warning(
        self, current_step_parameters: dict[str, ArduPilotParameter], fc_parameters: dict[str, float]
    ) -> tuple[str, str] | None:
        """
        Warn when ArduPilot would not use the Rangefinder component's serial port for the first rangefinder.

        ArduPilot gives the lowest-numbered port with the Rangefinder protocol to the first serial rangefinder.
        Call it with the step's final rows, after unsaved edits are restored. The flight controller's values count
        for the ports that the step does not set.
        """
        selected = str(self._rangefinder_connection().get("Type"))
        step_values = {name: row.get_new_value() for name, row in current_step_parameters.items()}
        if step_values.get(f"{selected}_PROTOCOL") != RANGEFINDER_SERIAL_PROTOCOL:
            return None
        ports = [
            port
            for name, value in {**fc_parameters, **step_values}.items()
            if self.is_serial_port(port := name.removesuffix("_PROTOCOL")) and value == RANGEFINDER_SERIAL_PROTOCOL
        ]
        first = min(ports, key=lambda port: int(port.removeprefix("SERIAL")))
        if first == selected:
            return None
        return (
            _("Rangefinder Configuration Warning"),
            _(
                "The Rangefinder component uses {selected}, but {first} is also set to Rangefinder.\n"
                "ArduPilot gives the lowest-numbered port to the first serial rangefinder, so it would use {first}.\n"
                "Connect the first rangefinder to the lowest-numbered port, or change {first}_PROTOCOL if it is not used."
            ).format(selected=selected, first=first),
        )

    def _rangefinder_connection(self) -> dict:
        """Return the flight controller connection of the Rangefinder component, or an empty dict."""
        components = self.variables.get("vehicle_components")
        rangefinder = components.get("Rangefinder") if isinstance(components, dict) else None
        connection = rangefinder.get("FC Connection") if isinstance(rangefinder, dict) else None
        return connection if isinstance(connection, dict) else {}

    def _apply_auto_imports(
        self,
        selected_file: str,
        fc_parameters: dict[str, float],
        current_step_parameters: dict[str, ArduPilotParameter],
        parameters_to_delete: set[str] | None = None,
    ) -> set[str]:
        """Automatically import non-default FC parameters and return their names."""
        step_dict = self.local_filesystem.configuration_steps.get(selected_file, {})
        if parameters_to_delete is None:
            parameters_to_delete = set()

        auto_importable_parameters = get_auto_importable_parameter_names(
            step_dict, fc_parameters, self.local_filesystem.param_default_dict
        )
        additions = self.local_filesystem.add_parameters.get(selected_file, ParDict())
        imported_parameters: set[str] = set()
        for live_key, live_value in fc_parameters.items():
            if (
                live_key not in auto_importable_parameters
                or live_key in current_step_parameters
                or live_key in parameters_to_delete
            ):
                continue

            # After an upload a rule-added value can become a non-default auto-import.
            reason = ""
            if live_key in additions and is_within_tolerance(live_value, additions[live_key].value):
                reason = additions[live_key].comment or ""
            param = Par(float(live_value), reason)
            current_step_parameters[live_key] = self.create_ardupilot_parameter(live_key, param, selected_file, fc_parameters)
            imported_parameters.add(live_key)

        return imported_parameters

    def _handle_connection_renaming(
        self,
        selected_file: str,
        variables: dict,
        *,
        serial_source: str,
        keep_source_protocol: bool,
        reserved_destinations: Iterable[str],
    ) -> tuple[list[tuple[str, str]], set[str], list[tuple[str, str]]]:
        """
        Calculate connection renaming operations for the selected file.

        This method calculates what renames should happen but does NOT modify
        filesystem.file_parameters. The operations are returned for the caller
        to apply to the domain model.

        Args:
            selected_file: The name of the selected parameter file
            variables: Dictionary of variables for parameter evaluation
            serial_source: Serial port that owns the connection settings in the file, if known
            keep_source_protocol: Leave the file port's protocol row in place when moving its other settings
            reserved_destinations: Names reserved by pending additions in the editor

        Returns:
            Tuple containing:
            - List of (title, message) tuples for UI info feedback
            - Set of parameter names to remove (duplicates)
            - List of (old_name, new_name) pairs to rename

        """
        new_connection_prefix = variables.get("new_connection_prefix")
        if not new_connection_prefix:
            return [], set(), []

        # Calculate rename operations WITHOUT mutating file_parameters
        try:
            duplicated_parameters, renamed_pairs = self.calculate_connection_rename_operations(
                self.local_filesystem.file_parameters[selected_file],
                new_connection_prefix,
                variables,
                component=self.local_filesystem.get_component(selected_file),
                serial_source=serial_source,
                keep_source_protocol=keep_source_protocol,
                reserved_destinations=reserved_destinations,
            )
        except ConfigurationStepEvalError as exc:
            logging_warning(
                _("Skipping connection renaming because evaluation failed: %s"),
                str(exc),
            )
            return [], set(), []

        ui_infos: list[tuple[str, str]] = []

        for old_name in duplicated_parameters:
            logging_info(_("Removing duplicate parameter %s"), old_name)
            info_msg = _("The parameter '{old_name}' was removed due to duplication.")
            ui_infos.append((_("Parameter Removed"), info_msg.format(**locals())))

        # Handle renamed parameters
        for old_name, new_name in renamed_pairs:
            logging_info(_("Renaming parameter %s to %s"), old_name, new_name)
            info_msg = _(
                "The parameter '{old_name}' was renamed to '{new_name}'.\n"
                "to obey the flight controller connection defined in the component editor window."
            )
            ui_infos.append((_("Parameter Renamed"), info_msg.format(**locals())))

        return ui_infos, duplicated_parameters, renamed_pairs

    def _create_domain_model_parameters(
        self, selected_file: str, fc_parameters: dict[str, float]
    ) -> dict[str, ArduPilotParameter]:
        """
        Create ArduPilotParameter domain model objects for each parameter in the file.

        Args:
            selected_file: The name of the selected parameter file
            fc_parameters: Dictionary of flight controller parameters

        Returns:
            Dictionary mapping parameter names to ArduPilotParameter objects

        """
        return {
            param_name: self.create_ardupilot_parameter(param_name, param, selected_file, fc_parameters)
            for param_name, param in self.local_filesystem.file_parameters[selected_file].items()
        }

    def filter_different_parameters(self, parameters: dict[str, ArduPilotParameter]) -> dict[str, ArduPilotParameter]:
        """
        Filter parameters to only include those that are different from FC values or missing from FC.

        Args:
            parameters: Dictionary of all parameters

        Returns:
            Dictionary of parameters that are different from FC

        """
        return {name: param for name, param in parameters.items() if param.is_different_from_fc or not param.has_fc_value}

    @staticmethod
    def _generate_connection_renames(parameters: list[str], new_connection_prefix: str) -> dict[str, str]:
        """
        Generate a dictionary of parameter renames based on a new connection prefix.

        Args:
            parameters: List of parameter names to potentially rename
            new_connection_prefix: The new prefix to apply (like "CAN2")

        Returns:
            Dictionary mapping old parameter names to new parameter names

        """
        renames: dict[str, str] = {}

        # Extract the type and number from the new connection prefix
        # Use regex to support multi-digit instance numbers (e.g., "SERIAL10" -> "SERIAL", "10")
        match = re.match(r"^([A-Z]+)(\d+)$", new_connection_prefix)
        if not match:
            return renames

        new_type = match.group(1)  # e.g., "CAN" from "CAN2", "SERIAL" from "SERIAL10"
        new_number = match.group(2)  # e.g., "2" from "CAN2", "10" from "SERIAL10"
        for param_name in parameters:
            parts = param_name.split("_")
            new_prefix = new_connection_prefix
            old_prefix = parts[0]
            is_exception_case = False
            # Bare CAN_ parameters do not belong to a numbered CAN connection.
            # Keep them unchanged when applying a CAN1/CAN2/... prefix.
            if new_type == "CAN" and old_prefix == "CAN" and (len(parts) < 2 or not re.match(r"^(P|D)\d+$", parts[1])):
                continue
            if new_type == "CAN" and len(parts) >= 2 and parts[0] == "CAN" and re.match(r"^P\d+$", parts[1]):
                old_prefix += "_" + parts[1]
                new_prefix = "CAN_P" + new_number
                is_exception_case = True
            if new_type == "CAN" and len(parts) >= 2 and parts[0] == "CAN" and re.match(r"^D\d+$", parts[1]):
                old_prefix += "_" + parts[1]
                new_prefix = "CAN_D" + new_number
                is_exception_case = True
            if (
                new_type == "SERIAL"
                and len(parts) >= 2
                and parts[0] == "BRD"
                and re.match(r"^SER\d+$", parts[1])  # codespell:ignore
            ):
                old_prefix += "_" + parts[1]
                new_prefix = "BRD_SER" + new_number
                is_exception_case = True

            if new_type in old_prefix or is_exception_case:
                renames[param_name] = param_name.replace(old_prefix, new_prefix, 1)

        return renames

    @staticmethod
    def calculate_connection_rename_operations(  # pylint: disable=too-many-arguments
        parameters: ParDict,
        new_connection_prefix: str,
        variables: dict[str, Any] | None = None,
        *,
        component: str | None = None,
        serial_source: str = "",
        keep_source_protocol: bool = False,
        reserved_destinations: Iterable[str] = (),
    ) -> tuple[set[str], list[tuple[str, str]]]:
        """
        Calculate connection prefix rename operations without mutating the parameters dictionary.

        This method determines which parameters should be renamed and which are duplicates,
        but does NOT modify the input dictionary. The caller is responsible for applying
        the operations to their domain model.

        Args:
            parameters: Dictionary of parameter objects to analyze (NOT modified)
            new_connection_prefix: The new prefix to apply
            variables: Optional dictionary of variables for evaluation
            component: Component associated with the step, if any
            serial_source: Serial port that owns the connection settings in the file, if known
            keep_source_protocol: Leave the file port's protocol row in place when moving its other settings
            reserved_destinations: Names reserved by pending additions in the editor

        Returns:
            Tuple containing:
            - Set of parameter names that should be removed (duplicates)
            - List of (old_name, new_name) pairs that should be renamed

        """
        if variables:
            # If variables provided, evaluate the new_connection_prefix
            new_connection_prefix = str(safe_evaluate(str(new_connection_prefix), variables))

        if not ConfigurationStepProcessor.allows_connection_rename(component, new_connection_prefix):
            return set(), []

        plan = ConfigurationStepProcessor.plan_file_connection_renames(
            parameters,
            new_connection_prefix,
            serial_source=serial_source,
            keep_source_protocol=keep_source_protocol,
            reserved_destinations=reserved_destinations,
        )
        return set(), plan.renames

    @classmethod
    def plan_file_connection_renames(
        cls,
        parameters: ParDict,
        destination: str,
        *,
        serial_source: str = "",
        keep_source_protocol: bool = False,
        reserved_destinations: Iterable[str] = (),
    ) -> ConnectionRenamePlan:
        """Plan renames from the saved rows and reserve any explicitly added destinations."""
        serial_destination = cls.is_serial_port(destination)
        owner = serial_source if serial_destination and serial_source else None
        candidates = cls._connection_rename_candidates(list(parameters), destination, owner=owner)
        if serial_destination:
            protocol = f"{destination}_PROTOCOL"
            if owner is not None and keep_source_protocol:
                candidates = {old: new for old, new in candidates.items() if new != protocol}
            elif owner is None and any(new == protocol and parameters[old].value != -1 for old, new in candidates.items()):
                # When the file port is unknown, prefer an enabled protocol.
                candidates = {old: new for old, new in candidates.items() if new != protocol or parameters[old].value != -1}
        return cls._classify_connection_renames(candidates, set(parameters).union(reserved_destinations))

    @classmethod
    def _connection_rename_candidates(cls, names: list[str], destination: str, *, owner: str | None) -> dict[str, str]:
        candidates = cls._generate_connection_renames(names, destination)
        if owner is None:
            return candidates
        owned = cls._generate_connection_renames(names, owner)
        return {old: new for old, new in candidates.items() if owned.get(old) == old}

    @staticmethod
    def _classify_connection_renames(candidates: dict[str, str], occupied: set[str]) -> ConnectionRenamePlan:
        renames: list[tuple[str, str]] = []
        conflicts: list[tuple[str, str]] = []
        for old, new in candidates.items():
            if old == new:
                continue
            if new in occupied:
                conflicts.append((old, new))
            else:
                renames.append((old, new))
                occupied.add(new)
        return ConnectionRenamePlan(renames, conflicts)

    @staticmethod
    def allows_connection_rename(component: str | None, destination: str) -> bool:
        """Only move serial settings for a rangefinder, since CAN ports and drivers are configured separately."""
        return component != "Rangefinder" or ConfigurationStepProcessor.is_serial_port(destination)

    @staticmethod
    def is_serial_port(connection: str) -> bool:
        """Whether a connection name is a numbered flight-controller serial port, e.g. SERIAL3."""
        return re.fullmatch(r"SERIAL\d+", connection) is not None

    @staticmethod
    def serial_port_prefixes(port: str) -> tuple[str, str]:
        """Return the prefixes for the port's settings and hardware flow control."""
        return f"{port}_", f"BRD_SER{port.removeprefix('SERIAL')}_"

    @staticmethod
    def evaluate_connection_change(
        expression: str, variables: dict[str, Any], old_components: dict, new_components: dict
    ) -> tuple[str, str] | None:
        """
        Evaluate a step's rename_connection expression for the current and the proposed components.

        Returns:
            (old, new) when the proposed components select a different connection, otherwise None.
            An old connection that cannot be evaluated is reported as an empty string.

        """

        def evaluate(components: dict) -> str | None:
            try:
                result = safe_evaluate(expression, {**variables, "vehicle_components": components})
            except ConfigurationStepEvalError:
                return None
            return result if isinstance(result, str) else None

        new = evaluate(new_components)
        old = evaluate(old_components) or ""
        if new is None or old == new:
            return None
        return old, new

    @classmethod
    def connection_rename_conflicts(cls, names: Iterable[str], old: str, new: str) -> list[tuple[str, str]]:
        """List (source, target) renames from the old to the new connection whose target name is already taken."""
        present = list(names)
        candidates = cls._connection_rename_candidates(present, new, owner=old)
        return cls._classify_connection_renames(candidates, set(present)).conflicts

    @staticmethod
    def can_disable_serial_protocol(
        port: str,
        doc_dict: Mapping[str, Any],
        fc_parameters: Mapping[str, float],
        *,
        fc_link_connected: bool,
        row_exists: bool,
    ) -> bool:
        """Allow disabling only a writable serial protocol that the connected firmware, or else the docs, know."""
        if not ConfigurationStepProcessor.is_serial_port(port):
            return False
        name = f"{port}_PROTOCOL"
        if doc_dict.get(name, {}).get("ReadOnly", False):
            return False
        if fc_parameters:
            return name in fc_parameters
        if fc_link_connected:
            return False
        return row_exists or name in doc_dict

    def create_ardupilot_parameter(
        self,
        param_name: str,
        param: Par,
        selected_file: str,
        fc_parameters: dict[str, float],
    ) -> ArduPilotParameter:
        """
        Create an ArduPilotParameter domain model object.

        Args:
            param_name: The name of the parameter
            param: The parameter object from the file
            selected_file: The name of the selected parameter file
            fc_parameters: Dictionary of flight controller parameters

        Returns:
            ArduPilotParameter: The created domain model parameter

        """
        # Get parameter metadata and default values
        metadata = self.local_filesystem.doc_dict.get(param_name, {})
        default_par = self.local_filesystem.param_default_dict.get(param_name, None)

        # Check if parameter is forced or derived
        forced_par = self.local_filesystem.forced_parameters.get(selected_file, ParDict()).get(param_name, None)
        derived_par = self.local_filesystem.derived_parameters.get(selected_file, ParDict()).get(param_name, None)

        # Get FC value if available
        fc_value = fc_parameters.get(param_name)
        step = self.local_filesystem.configuration_steps.get(selected_file, {})

        # Create domain model parameter
        return ArduPilotParameter(
            param_name,
            parameter_without_serial_metadata(param_name, param),
            metadata,
            default_par,
            fc_value,
            forced_par,
            derived_par,
            has_override_rule=param_name in step.get("forced_parameters", {})
            or param_name in step.get("derived_parameters", {}),
        )
