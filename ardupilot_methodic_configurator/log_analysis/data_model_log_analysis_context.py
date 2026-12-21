"""
Shared input context for deterministic log analysis.

SPDX-FileCopyrightText: 2024-2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-FileCopyrightText: 2026 Omkar Sarkar <omkarsarkar24@gmail.com>

SPDX-License-Identifier: GPL-3.0-or-later
"""

from copy import deepcopy
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from ardupilot_methodic_configurator.log_analysis.data_model_parameter_derivation import (
    ConfigurationStepParameterDeriver,
    ParameterDeriver,
)
from ardupilot_methodic_configurator.log_analysis.data_model_parameter_history import ParameterHistory
from ardupilot_methodic_configurator.log_analysis.utils import APMDoc

if TYPE_CHECKING:
    from ardupilot_methodic_configurator.backend_filesystem import LocalFilesystem


@dataclass(frozen=True)
class LogAnalysisInputs:
    """Project identity and configuration used for flight-log analysis."""

    project_vehicle_type: object
    project_firmware_version: object
    vehicle_components: dict[str, Any]
    configuration_steps: dict[str, Any]
    apm_doc: APMDoc | None

    @classmethod
    def from_filesystem(
        cls, filesystem: "LocalFilesystem", *, apm_doc: APMDoc | None = None, snapshot: bool = True
    ) -> "LogAnalysisInputs":
        """Read project inputs, copying them when analysis can outlive the current project state."""
        inputs = cls(
            project_vehicle_type=str(filesystem.vehicle_type),
            project_firmware_version=str(filesystem.fw_version),
            vehicle_components=(filesystem.vehicle_components_fs.data or {}).get("Components", {}),
            configuration_steps=filesystem.configuration_steps or {},
            apm_doc=apm_doc if apm_doc is not None else filesystem.doc_dict or None,
        )
        return deepcopy(inputs) if snapshot else inputs


@dataclass
class LogAnalysisContext:
    """All external inputs required to run log analysis deterministically."""

    parameters: dict[str, float]
    configuration_steps: dict[str, Any]
    vehicle_components: dict[str, Any] = field(default_factory=dict)
    apm_doc: APMDoc | None = None
    parameter_deriver: ParameterDeriver = field(default_factory=ConfigurationStepParameterDeriver)
    parameter_history: ParameterHistory = field(default_factory=ParameterHistory)
