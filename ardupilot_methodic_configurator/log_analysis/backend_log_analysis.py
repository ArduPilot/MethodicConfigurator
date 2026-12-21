"""
Backend orchestration for ArduPilot log analysis.

This module coordinates side-effecting data loading and pure data-model
analysis so frontends do not need to know the parser sequence.

SPDX-FileCopyrightText: 2024-2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-FileCopyrightText: 2026 Omkar Sarkar <omkarsarkar24@gmail.com>

SPDX-License-Identifier: GPL-3.0-or-later
"""

from collections.abc import Callable
from dataclasses import dataclass
from tempfile import TemporaryDirectory
from typing import Any

from ardupilot_methodic_configurator import _
from ardupilot_methodic_configurator.backend_bin_log import extract_log
from ardupilot_methodic_configurator.log_analysis.backend_data_sources import load_apm_pdef
from ardupilot_methodic_configurator.log_analysis.data_model_log_analysis import (
    LogSummary,
    analyze_log,
    validate_log_matches_vehicle,
)
from ardupilot_methodic_configurator.log_analysis.data_model_log_analysis_context import LogAnalysisContext, LogAnalysisInputs
from ardupilot_methodic_configurator.log_analysis.data_model_log_data import LogData
from ardupilot_methodic_configurator.log_analysis.utils import APMDoc


class MissingLogIdentityError(ValueError):
    """The log has no vehicle type or firmware version."""


def require_log_identity(log_data: LogData) -> tuple[str, tuple[int, int, int]]:
    """Return the vehicle and firmware identity when both are available."""
    if log_data.vehicle_type is None or log_data.firmware_version is None:
        msg = _("No firmware version information found in parsed log")
        raise MissingLogIdentityError(msg)
    return log_data.vehicle_type, log_data.firmware_version


def analyze_log_data(  # pylint: disable=too-many-arguments
    log_data: LogData,
    *,
    project_vehicle_type: object,
    project_firmware_version: object,
    vehicle_components: dict[str, Any] | None,
    configuration_steps: dict[str, Any] | None,
    apm_doc: APMDoc | None,
    validate_project: bool = True,
    check_cancelled: Callable[[], None] | None = None,
) -> LogSummary:
    """Validate and analyze already extracted log data."""
    if validate_project:
        validate_log_matches_vehicle(*require_log_identity(log_data), project_vehicle_type, project_firmware_version)

    if log_data.parameter_history is None:
        msg = _("Parsed log data has no parameter history")
        raise ValueError(msg)

    parameter_history = log_data.parameter_history
    context = LogAnalysisContext(
        parameters=parameter_history.latest_values,
        configuration_steps=configuration_steps or {},
        vehicle_components=vehicle_components or {},
        apm_doc=apm_doc,
        parameter_history=parameter_history,
    )
    return analyze_log(log_data, context, check_cancelled=check_cancelled)


def load_log_metadata(
    vehicle_directory: str | None,
    vehicle_type: str,
    firmware_version: str,
    *,
    check_cancelled: Callable[[], None] | None = None,
) -> APMDoc | None:
    """Load metadata for a mismatched log in an isolated temporary directory."""
    with TemporaryDirectory(dir=vehicle_directory) as temp_dir:
        if check_cancelled is not None:
            check_cancelled()
        return load_apm_pdef(
            temp_dir, vehicle_type, firmware_version, use_current_directory_cache=False, check_cancelled=check_cancelled
        )


@dataclass(frozen=True)
class LogAnalysisWorkflow:
    """Analyze a flight log with one extraction and the caller's project-mismatch policy."""

    inputs: LogAnalysisInputs
    resolve_mismatch: Callable[[ValueError, str, str], APMDoc | None] | None = None
    validate_project: bool = True
    same_vehicle_context_only: bool = False
    check_cancelled: Callable[[], None] | None = None

    def read(
        self,
        filepath: str,
        progress_callback: Callable[[int, int], None] | None = None,
        *,
        extract: Callable[[str, Callable[[int, int], None] | None], LogData] | None = None,
    ) -> LogData:
        """Extract once. Tk runs this stage on its extraction worker."""
        self._check_cancelled()
        data = (extract or extract_log)(filepath, progress_callback)
        self._check_cancelled()
        return data

    def complete(self, data: LogData, *, analyze_data: Callable[..., LogSummary] | None = None) -> LogSummary:
        """Resolve the project's metadata and analyze the arrays already in memory."""
        inputs = self.inputs
        apm_doc = inputs.apm_doc
        if self.validate_project:
            vehicle_type, version = require_log_identity(data)
            try:
                validate_log_matches_vehicle(
                    vehicle_type, version, inputs.project_vehicle_type, inputs.project_firmware_version
                )
            except ValueError as exc:
                if self.resolve_mismatch is None:
                    raise
                apm_doc = self.resolve_mismatch(exc, vehicle_type, ".".join(map(str, version)))

        self._check_cancelled()
        use_project_context = not self.same_vehicle_context_only or data.vehicle_type == inputs.project_vehicle_type
        summary = (analyze_data or analyze_log_data)(
            data,
            project_vehicle_type=inputs.project_vehicle_type,
            project_firmware_version=inputs.project_firmware_version,
            vehicle_components=inputs.vehicle_components if use_project_context else {},
            configuration_steps=inputs.configuration_steps if use_project_context else {},
            apm_doc=apm_doc,
            validate_project=False,
            check_cancelled=self.check_cancelled,
        )
        self._check_cancelled()
        return summary

    def _check_cancelled(self) -> None:
        if self.check_cancelled is not None:
            self.check_cancelled()


def analyze_log_file(  # noqa: PLR0913 # pylint: disable=too-many-arguments
    filepath: str,
    *,
    project_vehicle_type: object,
    project_firmware_version: object,
    vehicle_components: dict[str, Any] | None,
    configuration_steps: dict[str, Any] | None,
    apm_doc: APMDoc | None,
    log_vehicle_type: str | None = None,
    log_firmware_version: tuple[int, int, int] | None = None,
    validate_project: bool = True,
    progress_callback: Callable[[int, int], None] | None = None,
) -> LogSummary:
    """
    Load a .bin log, validate it against the active project, and return an analysis summary.

    Args:
        filepath: Path to the ArduPilot .bin log file.
        project_vehicle_type: Vehicle type from the active project.
        project_firmware_version: Firmware version from the active project.
        vehicle_components: Already loaded vehicle component data.
        configuration_steps: Already loaded Methodic Configurator steps.
        apm_doc: Already loaded parameter metadata.
        log_vehicle_type: Optional vehicle type override for callers that already know the log identity.
        log_firmware_version: Optional firmware version override for callers that already know the log identity.
        validate_project: Whether to reject logs that do not match the active project.
        progress_callback: Optional callback receiving whole-extraction progress as (current, total).

    """
    inputs = LogAnalysisInputs(
        project_vehicle_type, project_firmware_version, vehicle_components or {}, configuration_steps or {}, apm_doc
    )
    workflow = LogAnalysisWorkflow(inputs, validate_project=validate_project)
    log_data = workflow.read(filepath, progress_callback)

    if log_vehicle_type is not None and log_firmware_version is not None:
        log_data.vehicle_type = log_vehicle_type
        log_data.firmware_version = log_firmware_version

    return workflow.complete(log_data)
