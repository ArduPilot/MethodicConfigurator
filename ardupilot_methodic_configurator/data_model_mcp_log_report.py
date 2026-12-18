"""
Project log-analysis findings into report fields before transport encoding.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

import json
from collections.abc import Callable
from dataclasses import asdict
from pathlib import Path
from typing import Any

from ardupilot_methodic_configurator.data_model_mcp_dto import WireResult
from ardupilot_methodic_configurator.log_analysis.data_model_log_analysis import LogSummary
from ardupilot_methodic_configurator.log_analysis.data_model_log_report import build_report_status

_MAX_REPORT_BYTES = 500_000


def summary_to_dict(
    summary: LogSummary, *, path: Path, vehicle_type: str, firmware_version: tuple[int, int, int], detail: str
) -> dict[str, Any]:
    analysis = [asdict(item) for item in summary.analysis_results]
    suggestions = []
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
    result = {
        "log": {
            "path": str(path),
            "vehicle_type": vehicle_type,
            "firmware_version": ".".join(map(str, firmware_version)),
            **{
                k: getattr(summary, k)
                for k in ("file_size_bytes", "flight_duration_sec", "total_messages", "message_types", "parameter_count")
            },
        },
        "status": build_report_status(summary),
        "performance_monitor": {"status": summary.pm_status, "validation": summary.pm_validation},
        "data_availability": [{**asdict(item), "key": item.subsystem_key} for item in summary.availability_results],
        "analysis": analysis,
        "configuration_steps": summary.step_results,
        "suggested_parameter_changes": suggestions,
    }
    if detail == "full":
        result.update(hardware=summary.hardware_report, related_parameter_values=summary.related_parameter_values)
    return result


def build_log_report(
    summary: LogSummary,
    *,
    path: Path,
    vehicle_type: str,
    firmware_version: tuple[int, int, int],
    detail: str,
    check_request: Callable[[], None],
) -> WireResult:
    """Apply summary and byte limits to the projection without changing cached outcomes."""
    data = summary_to_dict(summary, path=path, vehicle_type=vehicle_type, firmware_version=firmware_version, detail=detail)
    data["truncated"] = False
    if detail == "summary":
        for entry in data["analysis"]:
            if len(entry["outcomes"]) > 20:
                del entry["outcomes"][20:]
                data["truncated"] = True
    result = WireResult.success(**data)
    if len(result.text) <= _MAX_REPORT_BYTES:
        return result

    data = result.data
    data["truncated"] = True
    data.pop("hardware", None)
    data.pop("related_parameter_values", None)
    for entry in data["analysis"]:
        del entry["outcomes"][5:]
    del data["suggested_parameter_changes"][100:]
    while True:
        check_request()
        result = WireResult.from_jsonable(data)
        if len(result.text) <= _MAX_REPORT_BYTES:
            return result
        sections = [v for v in data.values() if isinstance(v, list) and v]
        if not sections:
            return WireResult.success(log=data["log"], truncated=True)
        largest = max(sections, key=lambda section: len(json.dumps(section)))
        del largest[len(largest) // 2 :]
