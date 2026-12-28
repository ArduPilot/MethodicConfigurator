"""
Parameter metadata helpers for vehicle overview.

SPDX-FileCopyrightText: 2024-2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

import contextlib

from ardupilot_methodic_configurator.data_model_imu_calibration_parameters import ImuCalibrationParameters
from ardupilot_methodic_configurator.log_analysis.utils import APMDoc, find_matching_param_values


def tcal_enabled_codes(apm_doc: APMDoc | None, imu: ImuCalibrationParameters) -> set[str]:
    """Return the enable codes that apm.pdef.xml maps to enabled states, or the firmware's code 1 without metadata."""
    codes = find_matching_param_values(apm_doc, imu.tcal("ENABLE"), "Enabled") if apm_doc is not None else set()
    return codes or {"1"}


def enum_value_name(apm_doc: APMDoc | None, param_name: str, value: float | None) -> str | None:
    """Resolve the display name for an enum-like parameter value from apm.pdef.xml."""
    if apm_doc is None or value is None:
        return None

    with contextlib.suppress(TypeError, ValueError):
        key = str(int(value))
        values = apm_doc.get(param_name, {}).get("values", {})
        if isinstance(values, dict):
            resolved = values.get(key)
            if isinstance(resolved, str):
                return resolved

    return None
