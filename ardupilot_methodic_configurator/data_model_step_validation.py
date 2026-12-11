"""
data model step validation.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

from math import isfinite

from ardupilot_methodic_configurator.data_model_ardupilot_parameter import ArduPilotParameter


def parameter_issues(param: ArduPilotParameter, *, connected: bool, selected: bool, reboot: bool) -> list[dict[str, str]]:
    """Apply the table's range, bitmask, and editability rules to a step row."""
    issues = []

    def issue(severity: str, code: str, message: str) -> None:
        if message:
            issues.append({"parameter": param.name, "severity": severity, "code": code, "message": message})

    value = param.get_new_value()
    issue("error", "INVALID_NUMBER", param.is_invalid_number(value))
    issue("warning", "NEW_VALUE_OUT_OF_RANGE", param.is_above_limit() or param.is_below_limit())
    issue("warning", "FC_VALUE_OUT_OF_RANGE", param.fc_value_is_above_limit() or param.fc_value_is_below_limit())
    if isfinite(value):
        issue("warning", "UNKNOWN_BITMASK_BITS", param.has_unknown_bits_set())
    issue("warning", "UNKNOWN_BITMASK_BITS", param.fc_value_has_unknown_bits_set())
    if param.choices_dict and not param.is_in_values_dict:
        issue("warning", "VALUE_NOT_IN_CHOICES", "Value is outside the documented choices or presets.")
    if param.is_readonly:
        issue("warning", "READONLY_IN_STEP", "The flight controller marks this parameter read-only.")
    if param.is_manual_override:
        issue("info", "FORCED_OR_DERIVED_OVERRIDDEN", "Manual override is active.")
    if (param.is_dirty or param.is_different_from_fc) and not param.change_reason.strip():
        issue("warning", "MISSING_CHANGE_REASON", "Record the reason for this change.")
    if connected and not param.has_fc_value:
        issue("warning", "NOT_ON_FC", "Parameter is missing from the downloaded controller parameters.")
    if param.is_different_from_fc:
        if not selected:
            issue("info", "NOT_SELECTED_FOR_UPLOAD", "Parameter differs from the controller and is unselected.")
        if selected and reboot:
            issue("info", "REBOOT_REQUIRED", "Applying this parameter requires a reboot.")
        if param.is_calibration:
            issue("info", "CALIBRATION_PARAMETER", "Uploading this value would change a calibration.")
    return issues
