"""
Serialize log-analysis results for the versioned report schema.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

from typing import Any

from ardupilot_methodic_configurator.data_model_mcp_dto import to_jsonable
from ardupilot_methodic_configurator.log_analysis.data_model_log_analysis import LogSummary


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
