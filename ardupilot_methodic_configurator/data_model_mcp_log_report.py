"""
Project log-analysis findings into report fields before transport encoding.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

import json
from dataclasses import asdict, dataclass, replace
from heapq import nlargest
from pathlib import Path
from typing import Any

from ardupilot_methodic_configurator.data_model_mcp_dto import McpErrorCode, McpRequestError, WireResult, to_jsonable
from ardupilot_methodic_configurator.data_model_stages import current_stages
from ardupilot_methodic_configurator.log_analysis.data_model_log_analysis import LogSummary
from ardupilot_methodic_configurator.log_analysis.data_model_log_analysis_result import LogAnalysisResult
from ardupilot_methodic_configurator.log_analysis.data_model_log_report import (
    availability_parameter_fixes,
    build_report_status,
)

_MAX_REPORT_BYTES = 500_000
_SEVERITY_PRIORITY = {"critical": 2, "warning": 1}


@dataclass(frozen=True, slots=True)
class LogIdentity:
    """Identify the source log even when its findings have been truncated."""

    path: Path
    vehicle_type: str
    firmware_version: tuple[int, int, int]
    analysis_id: str


def summary_to_dict(summary: LogSummary, identity: LogIdentity, *, detail: str) -> dict[str, Any]:
    analysis = [asdict(item) for item in summary.analysis_results]
    severity_counts = {"informational": 0, "warning": 0, "critical": 0}
    suggestions = []
    for entry in analysis:
        entry["key"] = entry["subsystem_key"]
        for outcome in entry["outcomes"]:
            if outcome["severity"] is not None:
                severity_counts[outcome["severity"]] += 1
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
    availability_issues = (issue for availability in summary.availability_results for issue in availability.issues)
    suggestions.extend(
        {
            "parameter": name,
            "suggested_value": proposed,
            "current_log_value": current,
            "related_step": issues[0].config_step,
            "reason": "\n".join(dict.fromkeys(issue.message for issue in issues)),
        }
        for name, current, proposed, issues in availability_parameter_fixes(
            availability_issues, summary.related_parameter_values
        )
    )
    result: dict[str, Any] = {
        "analysis_id": identity.analysis_id,
        "log": {
            "path": str(identity.path),
            "vehicle_type": identity.vehicle_type,
            "firmware_version": ".".join(map(str, identity.firmware_version)),
            **{
                k: getattr(summary, k)
                for k in ("file_size_bytes", "flight_duration_sec", "total_messages", "message_types", "parameter_count")
            },
        },
        "status": {**asdict(build_report_status(summary)), "severity_counts": severity_counts},
        "performance_monitor": {"status": summary.pm_status, "validation": summary.pm_validation},
        "data_availability": [{**asdict(item), "key": item.subsystem_key} for item in summary.availability_results],
        "analysis": analysis,
        "configuration_steps": summary.step_results,
        "suggested_parameter_changes": suggestions,
    }
    if detail == "full":
        result.update(hardware=summary.hardware_report, related_parameter_values=summary.related_parameter_values)
    return result


def build_detail_page(analysis: LogAnalysisResult, path: Path, analysis_id: str, offset: int) -> WireResult:
    """Return a bounded page without copying or serializing the rest of the cached outcomes."""
    total = len(analysis.outcomes)
    if not 0 <= offset <= total:
        raise McpRequestError(McpErrorCode.INVALID_VALUE, "Offset is outside the analysis outcomes.")

    page = WireResult.success(
        analysis_id=analysis_id, analysis=replace(analysis, outcomes=[]), log={"path": path}, next_offset=None
    )
    if len(page.text) > _MAX_REPORT_BYTES:
        raise McpRequestError(McpErrorCode.LOG_ANALYSIS_FAILED, "Subsystem metadata exceeds the detail page size limit.")
    # WireResult uses ASCII JSON. Reserve space for the longest cursor and each list separator.
    remaining = _MAX_REPORT_BYTES - len(page.text) - len(str(total))
    outcomes = page.data["analysis"]["outcomes"]
    for index in range(offset, total):
        outcome = to_jsonable(analysis.outcomes[index])
        size = len(json.dumps(outcome)) + 2
        if size > remaining:
            if not outcomes:
                raise McpRequestError(McpErrorCode.LOG_ANALYSIS_FAILED, "An outcome exceeds the detail page size limit.")
            page.data["next_offset"] = index
            break
        outcomes.append(outcome)
        remaining -= size
    return WireResult.from_jsonable(page.data)


def _limit_findings(outcomes: list[dict[str, Any]], limit: int) -> None:
    """Choose the most severe findings and display them in their original order."""
    if len(outcomes) > limit:
        selected = nlargest(limit, range(len(outcomes)), key=lambda i: _SEVERITY_PRIORITY.get(outcomes[i]["severity"], 0))
        outcomes[:] = [outcomes[i] for i in sorted(selected)]


def _trim_unreportable_analysis(analysis: list[dict[str, Any]], budget: int) -> list[dict[str, Any]]:
    """Keep only subsystems and findings that could fit in a report on their own."""
    retained = []
    for entry in analysis:
        remaining = budget - len(json.dumps({**entry, "outcomes": []}))
        if remaining < 0:
            continue
        outcomes = [outcome for outcome in entry["outcomes"] if len(json.dumps(outcome)) <= remaining]
        if outcomes or not entry["outcomes"]:
            retained.append({**entry, "outcomes": outcomes})
    return retained


def _shrink_analysis(analysis: list[dict[str, Any]]) -> None:
    """Drop the largest finding of the lowest severity, leaving other findings readable."""
    candidates = [
        (_SEVERITY_PRIORITY.get(outcome["severity"], 0), -len(json.dumps(outcome)), i, j)
        for i, entry in enumerate(analysis)
        for j, outcome in enumerate(entry["outcomes"])
    ]
    if not candidates:
        # A subsystem description alone can exceed the remaining budget.
        del analysis[max(range(len(analysis)), key=lambda i: len(json.dumps(analysis[i])))]
        return
    _, _, subsystem, index = min(candidates)
    outcomes = analysis[subsystem]["outcomes"]
    del outcomes[index]
    if not outcomes:
        del analysis[subsystem]


def build_log_report(
    summary: LogSummary,
    identity: LogIdentity,
    *,
    detail: str,
) -> WireResult:
    """Apply summary and byte limits to the projection without changing cached outcomes."""
    data = to_jsonable({**summary_to_dict(summary, identity, detail=detail), "ok": True})
    original_analysis = data["analysis"]
    keys = [entry["key"] for entry in original_analysis]
    data["analysis_keys"] = keys
    data["truncated"] = False
    if detail == "summary":
        data["analysis"] = [{**entry, "outcomes": entry["outcomes"].copy()} for entry in original_analysis]
        for entry in data["analysis"]:
            if len(entry["outcomes"]) > 20:
                _limit_findings(entry["outcomes"], 20)
                data["truncated"] = True
    result = WireResult.from_jsonable(data)
    if len(result.text) <= _MAX_REPORT_BYTES:
        return result

    data["truncated"] = True
    data.pop("hardware", None)
    data.pop("related_parameter_values", None)
    empty_report = {key: [] if key != "analysis_keys" and isinstance(value, list) else value for key, value in data.items()}
    budget = _MAX_REPORT_BYTES - len(WireResult.from_jsonable(empty_report).text)
    stages = current_stages()
    data["analysis"] = stages.run(_trim_unreportable_analysis, original_analysis, budget)
    for entry in data["analysis"]:
        _limit_findings(entry["outcomes"], 5)
    del data["suggested_parameter_changes"][100:]
    while True:
        result = stages.run(WireResult.from_jsonable, data)
        if len(result.text) <= _MAX_REPORT_BYTES:
            return result
        sections = [v for k, v in data.items() if k != "analysis_keys" and isinstance(v, list) and v]
        if not sections:
            return WireResult.success(
                analysis_id=identity.analysis_id, log=data["log"], status=data["status"], analysis_keys=keys, truncated=True
            )
        largest = max(sections, key=lambda section: len(json.dumps(section)))
        if largest is data["analysis"]:
            _shrink_analysis(largest)
        else:
            del largest[len(largest) // 2 :]
