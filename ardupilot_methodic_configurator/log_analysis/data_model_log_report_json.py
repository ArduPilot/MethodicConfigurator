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


def build_log_analysis_report(summary: LogSummary, vehicle_components: dict, *, start_time_us: float = 0) -> dict[str, Any]:
    duration = (summary.flight_duration_sec or 0) * 1e6
    availability = []
    for result in summary.availability_results:
        issues = [{**to_jsonable(i), "step_info": None, "param_info": None} for i in result.issues]
        availability.append(
            {
                "name": result.name,
                "available": result.available,
                "state": result.state.value,
                "reason": result.reason,
                "issues": issues,
                "related_step": result.related_step or "",
            }
        )
    analysis: list[dict[str, Any]] = []
    for available, check in summary.paired_availability_and_analysis_results():
        if check is None:
            analysis.append({"name": available.name, "status": "pending", "reason": available.reason})
        else:
            outcomes = [{**to_jsonable(o), "step_info": None, "param_info": None} for o in check.outcomes]
            analysis.append(
                {
                    "name": check.name or available.name,
                    "status": "completed",
                    "available": check.available,
                    "reason": check.reason,
                    "related_step": check.related_step or "",
                    "outcomes": outcomes,
                }
            )
    return {
        "schema_version": 1,
        "flight": {"start_time_us": start_time_us, "end_time_us": start_time_us + duration, "duration_us": duration},
        "vehicle_components": vehicle_components,
        "data_availability": availability,
        "analysis": analysis,
    }
