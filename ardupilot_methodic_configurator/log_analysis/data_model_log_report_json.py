"""
Serialize log-analysis results for MCP and the versioned report schema.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

from typing import Any

from ardupilot_methodic_configurator.data_model_mcp_dto import to_jsonable
from ardupilot_methodic_configurator.log_analysis.data_model_log_analysis import LogSummary
from ardupilot_methodic_configurator.log_analysis.data_model_log_report import build_report_status


def summary_to_dict(summary: LogSummary, *, detail: str = "summary") -> dict[str, Any]:
    analysis = to_jsonable(summary.analysis_results)
    suggestions = []
    truncated = False
    for entry in analysis:
        entry["key"] = entry["subsystem_key"]
        for outcome in entry["outcomes"]:
            name = outcome.get("param_name")
            outcome["parameter"] = name
            if name and outcome.get("suggested_value") is not None:
                suggestions.append(
                    {
                        "parameter": name,
                        "suggested_value": outcome["suggested_value"],
                        "current_log_value": summary.related_parameter_values.get(name),
                        "related_step": outcome["related_step"],
                        "reason": outcome["message"],
                    }
                )
        if detail == "summary" and len(entry["outcomes"]) > 20:
            entry["outcomes"] = entry["outcomes"][:20]
            truncated = True
    result = {
        "log": {
            k: getattr(summary, k)
            for k in ("file_size_bytes", "flight_duration_sec", "total_messages", "message_types", "parameter_count")
        },
        "status": build_report_status(summary),
        "performance_monitor": {"status": summary.pm_status, "validation": summary.pm_validation},
        "data_availability": [{**to_jsonable(item), "key": item.subsystem_key} for item in summary.availability_results],
        "analysis": analysis,
        "configuration_steps": summary.step_results,
        "suggested_parameter_changes": suggestions,
        "truncated": truncated,
    }
    if detail == "full":
        result.update(hardware=summary.hardware_report, related_parameter_values=summary.related_parameter_values)
    return dict(to_jsonable(result))
