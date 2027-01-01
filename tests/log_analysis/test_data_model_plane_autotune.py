#!/usr/bin/env python3
"""
Behavioral evidence contracts for Plane AUTOTUNE detection.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2026 Donald Smith

SPDX-License-Identifier: GPL-3.0-or-later
"""

import ast
import json
import math
from dataclasses import asdict
from pathlib import Path

import jsonschema
import numpy as np
import pytest

from ardupilot_methodic_configurator.log_analysis.data_model_availability_plane_autotune import (
    PlaneAutotuneAnalysis,
    PlaneAutotuneAvailabilityModel,
)
from ardupilot_methodic_configurator.log_analysis.data_model_log_analysis import analyze_log
from ardupilot_methodic_configurator.log_analysis.data_model_log_analysis_context import LogAnalysisContext
from ardupilot_methodic_configurator.log_analysis.data_model_log_analysis_result import LogAnalysisResult
from ardupilot_methodic_configurator.log_analysis.data_model_log_availability import LogAvailabilityResult
from ardupilot_methodic_configurator.log_analysis.data_model_log_data import LogData, MessageSchema
from ardupilot_methodic_configurator.log_analysis.data_model_log_report import build_report_status
from ardupilot_methodic_configurator.log_analysis.data_model_plane_autotune import (
    EvidenceState,
)
from ardupilot_methodic_configurator.log_analysis.data_model_plane_autotune import (
    PlaneAutotuneAxis as Axis,
)
from ardupilot_methodic_configurator.log_analysis.data_model_plane_autotune import (
    PlaneAutotuneDetector as Detector,
)
from ardupilot_methodic_configurator.log_analysis.data_model_plane_autotune import (
    SessionTermination as Termination,
)


@pytest.mark.parametrize("reverse", [False, True])
@pytest.mark.parametrize("empty_ver", [False, True])
@pytest.mark.parametrize("patch", [2, 4])
def test_raw_identity_reconciliation_is_independent_of_order_and_empty_format(
    reverse: bool, empty_ver: bool, patch: int
) -> None:
    banners = ["ArduPlane V04.07", f"ArduPlane V4.7.0{patch}"]
    if reverse:
        banners.reverse()
    data = log([(0, banners[0]), (0, banners[1]), (1, "Started autotune")], [])
    data.firmware_version = (4, 7, 0)
    if empty_ver:
        data.add_message_columns("VER", np.array([], dtype=[("FWS", "U100"), ("Maj", "u1"), ("Min", "u1"), ("Pat", "u1")]))
    evidence = Detector.detect(data)
    assert evidence.firmware_supported
    assert len(evidence.sessions) == 1
    assert ("FUTURE_47_PATCH_COMPATIBILITY_ASSUMED" in evidence.qualifications) is (patch == 4)


@pytest.mark.parametrize("case", ["orphan", "boundary", "invalid"])
def test_real_report_counts_unassigned_limitation_once(case: str) -> None:
    messages: list[tuple[float, str]] = (
        [(1, "Started autotune"), (3, "Stopped autotune")] if case != "orphan" else [(3, "Roll: Finished")]
    )
    cases: dict[str, list[tuple[float, float]]] = {
        "orphan": [(2, 0), (2, 1)],
        "boundary": [(3, 0), (3, 1)],
        "invalid": [(2, 99)],
    }
    activity = cases[case]
    data = log(messages, activity)
    summary = analyze_log(
        data,
        LogAnalysisContext(parameters={}, configuration_steps={}),
        [(PlaneAutotuneAvailabilityModel, PlaneAutotuneAnalysis)],
    )
    assert len(summary.availability_results[-1].issues) == 2  # Build detail and one ownership limitation.
    assert build_report_status(summary).problem_count == sum(len(item.issues) for item in summary.availability_results)
    if case == "orphan":
        assert not Detector.detect(data).sessions
        assert "may have occurred before logging began" in summary.analysis_results[0].reason
    assert all(row.severity == "informational" for row in summary.analysis_results[0].outcomes)


def log(
    messages: list[tuple[float, str]] | None = None,
    activity: list[tuple[float, float]] | None = None,
    *,
    raw: bool = False,
) -> LogData:
    """Provide AMC arrays with realistic timestamp scaling and no MODE/GPS."""
    data = LogData(vehicle_type="ArduPlane", firmware_version=(4, 7, 2))
    for name, rows, column, kind in (("MSG", messages, "Message", "U100"), ("ATRP", activity, "Axis", "f8")):
        if rows is None:
            continue
        fields = ["TimeUS", column]
        values = [(t * (1e6 if raw else 1), value) for t, value in rows]
        schema = MessageSchema(name, 1, 0, "", fields, ["us", ""], ["s", ""], [1e-6 if raw else 1, 1], [False, False])
        data.add_message_columns(name, np.array(values, dtype=[("TimeUS", "f8"), (column, kind)]), schema)
    return data


def test_completion_and_activity_are_independent_without_mode_or_gps() -> None:
    data = log(
        [(1, "Started autotune"), (1, "Autotuning roll pitch yaw"), (3, "Pitch: Finished"), (4, "Stopped autotune")],
        [(2, 0), (2, 1)],
    )
    columns = data.get_message_columns("ATRP")
    assert columns is not None
    original = columns.copy()
    result = Detector.detect(data)
    session = result.sessions[0]
    assert session.termination is Termination.STOP_OBSERVED
    assert session.selected_axes == (Axis.ROLL, Axis.PITCH, Axis.YAW)
    assert session.axes[Axis.ROLL].activity_count == 1
    assert session.axes[Axis.ROLL].milestones == []
    assert session.axes[Axis.PITCH].milestones[0].time_s == 3
    assert session.axes[Axis.YAW].activity_count == 0
    after = data.get_message_columns("ATRP")
    assert after is not None
    np.testing.assert_array_equal(after, original)


@pytest.mark.parametrize(("activity", "count", "state"), [(None, None, EvidenceState.MISSING), ([], 0, EvidenceState.VALID)])
def test_missing_activity_differs_from_no_observations(
    activity: list[tuple[float, float]] | None, count: int | None, state: EvidenceState
) -> None:
    result = Detector.detect(log([(1, "Started autotune"), (2, "Roll: Finished")], activity))
    assert result.activity_state is state
    assert result.sessions[0].axes[Axis.ROLL].activity_count == count
    assert len(result.sessions[0].axes[Axis.ROLL].milestones) == 1
    assert result.sessions[0].end is None
    assert result.sessions[0].termination is Termination.STOP_NOT_OBSERVED


def test_same_family_order_and_repeated_milestones_survive_restarts() -> None:
    result = Detector.detect(
        log(
            [
                (1, "Started autotune"),
                (1, "Roll: Finished"),
                (1, "Roll: Finished"),
                (1, "Started autotune"),
                (1, "Pitch: Finished"),
                (1, "Stopped autotune"),
                (1, "Yaw: Finished"),
            ],
            [],
        )
    )
    first, second = result.sessions
    assert first.termination is Termination.RESTARTED
    assert len(first.axes[Axis.ROLL].milestones) == 2
    assert [e.ordinal for e in first.axes[Axis.ROLL].milestones] == [1, 2]
    assert len(second.axes[Axis.PITCH].milestones) == 1
    assert result.unassigned[0].axis is Axis.YAW


def test_boundary_activity_is_unassigned_but_interior_samples_remain() -> None:
    result = Detector.detect(
        log(
            [(1, "Started autotune"), (3, "Started autotune"), (5, "Stopped autotune")],
            [(0, 0), (1, 0), (2, 0), (3, 0), (4, 1), (5, 1), (6, 1)],
        )
    )
    assert result.sessions[0].axes[Axis.ROLL].activity_count == 1
    assert result.sessions[1].axes[Axis.PITCH].activity_count == 1
    assert [e.time_s for e in result.unassigned] == [0, 1, 3, 5, 6]
    assert result.issues.count("ATRP_BOUNDARY_ORDER_AMBIGUOUS") == 1


def test_orphans_do_not_invent_sessions() -> None:
    result = Detector.detect(log([(1, "Stopped autotune"), (2, "Roll: Finished")], [(1.5, 0)]))
    assert not result.sessions
    assert {e.kind for e in result.unassigned} == {"stop", "finished", "activity"}


@pytest.mark.parametrize("times", [(2, 1), (math.nan, 2), (math.inf, 2), (-1, 2)])
def test_invalid_message_time_cannot_invent_session_ownership(times: tuple[float, float]) -> None:
    result = Detector.detect(log([(times[0], "Started autotune"), (times[1], "Roll: Finished")], [(1.5, 0)]))
    assert result.message_state is EvidenceState.INVALID
    assert not result.sessions
    assert result.unassigned


@pytest.mark.parametrize("activity", [[(2, 0), (1, 0)], [(math.nan, 0)], [(2, 0.5)], [(2, 3)]])
def test_invalid_activity_does_not_erase_valid_completion(activity: list[tuple[float, float]] | None) -> None:
    result = Detector.detect(log([(0, "Started autotune"), (3, "Roll: Finished")], activity))
    assert result.activity_state is EvidenceState.INVALID
    assert result.sessions[0].axes[Axis.ROLL].activity_count is None
    assert len(result.sessions[0].axes[Axis.ROLL].milestones) == 1


@pytest.mark.parametrize("raw", [False, True])
def test_schema_scaled_time_and_duplicate_activity_are_not_rejected(raw: bool) -> None:
    result = Detector.detect(log([(1, "Started autotune"), (3, "Stopped autotune")], [(2, 0), (2, 0)], raw=raw))
    assert result.sessions[0].start.time_s == 1
    assert result.sessions[0].end is not None
    assert result.sessions[0].end.time_s == 3
    assert result.sessions[0].axes[Axis.ROLL].activity_count == 2
    assert result.activity_state is EvidenceState.VALID


@pytest.mark.parametrize("patch", [0, 1, 2, 3, 4])
def test_family_gate_does_not_require_patch_allowlist(patch: int) -> None:
    data = log([], [])
    data.firmware_version = (4, 7, patch)
    result = Detector.detect(data)
    assert result.firmware_supported
    assert ("FUTURE_47_PATCH_COMPATIBILITY_ASSUMED" in result.qualifications) == (patch > 3)


@pytest.mark.parametrize(
    ("vehicle", "version"),
    [("ArduCopter", (4, 7, 0)), ("ArduPlane", None), (None, (4, 7, 0)), ("ArduPlane", (4, 6, 3)), ("ArduPlane", (4, 8, 0))],
)
def test_unsupported_identity_does_not_produce_interpreted_sessions(
    vehicle: str | None, version: tuple[int, int, int] | None
) -> None:
    data = log([(1, "Started autotune")], [])
    data.vehicle_type, data.firmware_version = vehicle, version
    result = Detector.detect(data)
    assert not result.firmware_supported
    assert not result.sessions


@pytest.mark.parametrize("selection", ["Autotuning roll pitch", "Autotuning pitch roll"])
def test_reordered_equivalent_selection_is_not_a_conflict(selection: str) -> None:
    result = Detector.detect(log([(1, "Started autotune"), (1, "Autotuning roll pitch"), (2, selection)], []))
    assert not result.sessions[0].selection_ambiguous


@pytest.mark.parametrize("text", ["Autotuning yaw", "Autotuning roll roll", "Autotuning invalid"])
def test_conflicting_or_invalid_selection_stays_unknown(text: str) -> None:
    result = Detector.detect(log([(1, "Started autotune"), (1, "Autotuning roll"), (2, text), (3, "Autotuning roll")], []))
    assert result.sessions[0].selection_ambiguous
    assert result.sessions[0].selected_axes is None


def test_missing_fields_do_not_silently_claim_no_activity() -> None:
    data = log([(1, "Started autotune")], [(2, 0)])
    data.add_message_columns("ATRP", np.array([(2,)], dtype=[("TimeUS", "f8")]))
    result = Detector.detect(data)
    assert result.activity_state is EvidenceState.MISSING
    assert result.sessions[0].axes[Axis.ROLL].activity_count is None


def test_similar_messages_do_not_fabricate_milestones() -> None:
    result = Detector.detect(
        log([(1, "Started autotune"), (2, "Roll: Finished successfully"), (3, "roll: Finished"), (4, "Autotune complete")], [])
    )
    assert not result.sessions[0].axes[Axis.ROLL].milestones


@pytest.mark.parametrize(
    ("label", "supported", "qualified"),
    [
        ("ArduPlane V4.7.2 (fb773567)", True, False),
        ("ArduPlane V4.7.0-beta7 (97775f82)", True, False),
        ("ArduPlane V4.7.2-custom", True, True),
        ("custom build", True, True),
        ("ArduPlane V4.6.3", False, True),
        ("ArduCopter V4.7.2", False, True),
    ],
)
def test_build_qualification_and_conflicting_identity(label: str, supported: bool, qualified: bool) -> None:
    data = log([(1, "Started autotune")], [])
    if "beta7" in label:
        data.firmware_version = (4, 7, 0)
    data.add_message_columns("VER", np.array([(label,)], dtype=[("FWS", "U100")]))
    result = Detector.detect(data)
    assert result.firmware_supported is supported
    assert ("UNVERIFIED_PRERELEASE_OR_CUSTOM_BUILD" in result.qualifications) is qualified
    assert bool(result.sessions) is supported


def test_explicit_empty_selection_is_distinct_from_unknown_selection() -> None:
    data = log([(1, "Started autotune"), (1, "Autotuning ")], [])
    assert Detector.detect(data).sessions[0].selected_axes == ()
    unknown = Detector.detect(log([(1, "Started autotune")], []))
    assert unknown.sessions[0].selected_axes is None


def test_atrp_only_evidence_remains_unassigned_without_fabricating_sessions() -> None:
    result = Detector.detect(log(None, [(2, 0), (3, 1)]))
    assert result.message_state is EvidenceState.MISSING
    assert result.activity_state is EvidenceState.VALID
    assert not result.sessions
    assert [e.axis for e in result.unassigned] == [Axis.ROLL, Axis.PITCH]


def test_zero_time_and_equal_message_times_are_usable() -> None:
    result = Detector.detect(log([(0, "Started autotune"), (0, "Roll: Finished"), (0, "Stopped autotune")], []))
    assert result.message_state is EvidenceState.VALID
    assert result.sessions[0].end is not None
    assert result.sessions[0].end.time_s == 0
    assert len(result.sessions[0].axes[Axis.ROLL].milestones) == 1


def test_backward_jump_preserves_later_valid_observations_unassigned() -> None:
    result = Detector.detect(
        log([(10, "Started autotune"), (1, "Roll: Finished"), (2, "Pitch: Finished")], [(10, 0), (1, 1), (2, 2)])
    )
    assert not result.sessions
    assert [(e.time_s, e.kind) for e in result.unassigned] == [
        (10, "start"),
        (1, "finished"),
        (2, "finished"),
        (10, "activity"),
        (1, "activity"),
        (2, "activity"),
    ]


def test_audited_beta_and_stable_builds_avoid_generic_warnings() -> None:
    for label, version, expected in [
        ("ArduPlane V4.7.2 (fb773567)", (4, 7, 2), []),
        ("ArduPlane V4.7.0-beta7 (97775f82)", (4, 7, 0), ["AUDITED_PRERELEASE_97775F82"]),
    ]:
        data = log([], [])
        data.firmware_version = version
        data.add_message_columns("VER", np.array([(label,)], dtype=[("FWS", "U100")]))
        assert Detector.detect(data).qualifications == expected


def integrated(data: LogData) -> tuple[LogAvailabilityResult, LogAnalysisResult | None]:
    """Run the actual registered subsystem through the AMC pipeline."""
    data.add_message_columns("VER", np.array([("ArduPlane V4.7.2 (fb773567)",)], dtype=[("FWS", "U100")]))
    summary = analyze_log(data, LogAnalysisContext(parameters={}, configuration_steps={}))
    return next(
        pair for pair in summary.paired_availability_and_analysis_results() if pair[0].subsystem_key == "plane_autotune"
    )


def test_registry_returns_flat_chronological_events_without_recommendations() -> None:
    data = log(
        [
            (1, "Started autotune"),
            (1, "Autotuning roll pitch yaw"),
            (3, "Pitch: Finished"),
            (4, "Roll: Finished"),
            (5, "Roll: Finished"),
            (6, "Stopped autotune"),
        ],
        [(2, 0), (2, 1)],
    )
    columns = data.get_message_columns("MSG")
    assert columns is not None
    original = columns.copy()
    availability, analysis = integrated(data)
    assert analysis is not None
    assert availability.available
    assert availability.issues == []
    assert availability.name == analysis.name == "Plane AUTOTUNE Analysis"
    assert availability.state == "info"
    timed = [row for row in analysis.outcomes if row.timestamp_us is not None]
    assert [row.timestamp_us for row in timed] == [1e6, 3e6, 4e6, 5e6, 6e6]
    assert all(row.group == "Session 1" and row.severity == "informational" for row in timed)
    assert sum("Roll completion milestone" in row.message for row in timed) == 2
    assert any("Yaw selected; no AUTOTUNE records assigned" in row.message for row in analysis.outcomes)
    assert all(row.suggested_value is None and row.param_name is None for row in analysis.outcomes)
    assert all("success" not in row.message.lower() and "failed" not in row.message.lower() for row in analysis.outcomes)
    after = data.get_message_columns("MSG")
    assert after is not None
    np.testing.assert_array_equal(after, original)


@pytest.mark.parametrize("activity", [None, []])
def test_open_session_preserves_milestones_and_distinguishes_missing_activity(
    activity: list[tuple[float, float]] | None,
) -> None:
    availability, analysis = integrated(log([(1, "Started autotune"), (2, "Roll: Finished")], activity))
    assert analysis is not None
    assert availability.available
    assert any(row.timestamp_us == 2e6 and "completion milestone" in row.message for row in analysis.outcomes)
    stop = next(row for row in analysis.outcomes if "stop was not observed" in row.message)
    assert stop.severity == "warning"
    assert stop.timestamp_us is None
    assert stop.end_timestamp_us is None
    assert any("AUTOTUNE records are unavailable" in row.message for row in analysis.outcomes) is (activity is None)


@pytest.mark.parametrize(
    ("messages", "activity", "available"),
    [(None, None, False), ([], [], True), (None, [(2, 0)], True), ([(1, "Roll: Finished")], None, True)],
)
def test_availability_distinguishes_no_evidence_no_activity_and_partial_evidence(
    messages: list[tuple[float, str]] | None, activity: list[tuple[float, float]] | None, available: bool
) -> None:
    availability, analysis = integrated(log(messages, activity))
    assert availability.available is available
    if available:
        assert analysis is not None
        if messages == [] and activity == []:
            assert "No AUTOTUNE records" in analysis.reason
        elif messages is None:
            assert "no session boundaries" in analysis.reason
            assert all(row.group != "Session 1" for row in analysis.outcomes)
        else:
            assert any("Unassigned observation: Roll completion" in row.message for row in analysis.outcomes)


def test_repeated_diagnostics_are_aggregated_and_never_severe() -> None:
    availability, analysis = integrated(
        log([(1, "Started autotune"), (3, "Stopped autotune")], [(1, 0), (1, 1), (3, 0), (3, 1)])
    )
    assert analysis is not None
    assert sum("session boundaries cannot" in issue.message for issue in availability.issues) == 1
    assert not any("session boundaries cannot" in row.message for row in analysis.outcomes)
    assert any("Completion milestones do not establish" in row.message for row in analysis.outcomes)
    assert all(row.severity in ("warning", "informational") for row in analysis.outcomes)


def test_unsupported_model_returns_reason_without_interpreted_findings() -> None:

    data = log([(1, "Started autotune")], [])
    data.firmware_version = (4, 6, 3)
    context = LogAnalysisContext(parameters={}, configuration_steps={})
    assert not PlaneAutotuneAvailabilityModel(data, context).check().available
    result = PlaneAutotuneAnalysis(data, context).analyse()
    assert not result.available
    assert not result.outcomes
    assert "firmware identity" in result.reason


def test_existing_json_schema_accepts_new_analysis_outcomes() -> None:

    availability, result = integrated(log([(1, "Started autotune"), (2, "Roll: Finished"), (3, "Stopped autotune")], []))
    assert result is not None
    assert availability.subsystem_key == result.subsystem_key == "plane_autotune"
    path = Path(__file__).parents[2] / "ardupilot_methodic_configurator/log_analysis/log_analysis_report_schema.json"
    schema = json.loads(path.read_text())
    validator = jsonschema.Draft202012Validator({"$ref": "#/$defs/analysis_outcome", "$defs": schema["$defs"]})
    for row in result.outcomes:
        exported = asdict(row) | {"step_info": None, "param_info": None}
        validator.validate(exported)
        assert json.loads(json.dumps(exported))["message"] == row.message


def test_translatable_wrapper_strings_are_literal_complete_messages() -> None:

    path = Path(__file__).parents[2] / "ardupilot_methodic_configurator/log_analysis/data_model_availability_plane_autotune.py"
    calls = [
        node
        for node in ast.walk(ast.parse(path.read_text()))
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id == "_"
    ]
    assert calls
    assert all(isinstance(call.args[0], ast.Constant) and isinstance(call.args[0].value, str) for call in calls)


@pytest.mark.parametrize(("vehicle", "version"), [("ArduCopter", (4, 7, 0)), ("ArduPlane", (4, 6, 3))])
def test_out_of_scope_vehicle_or_firmware_is_not_a_problem_warning(
    vehicle: str | None, version: tuple[int, int, int] | None
) -> None:
    data = log([], [])
    data.vehicle_type, data.firmware_version = vehicle, version
    availability, analysis = integrated(data)
    assert not availability.available
    assert availability.state == "info"
    assert not availability.issues
    assert analysis is None


def test_no_tuning_messages_without_activity_telemetry_is_normal() -> None:
    availability, analysis = integrated(log([(1, "Ordinary flight message")], None))
    assert analysis is not None
    assert availability.available
    assert availability.state == "info"
    assert not availability.issues
    assert any("Axis AUTOTUNE records are unavailable" in row.message for row in analysis.outcomes)
    assert "No AUTOTUNE records" in availability.reason
    assert "No AUTOTUNE records" in analysis.reason
    assert all(row.severity == "informational" for row in analysis.outcomes)


@pytest.mark.parametrize(
    ("vehicle", "version", "reason"),
    [
        ("ArduCopter", (4, 7, 0), "Plane AUTOTUNE Analysis does not apply to this vehicle."),
        ("ArduPlane", (4, 6, 3), "Plane AUTOTUNE Analysis currently supports ArduPlane 4.7.x only."),
    ],
)
def test_exclusion_reasons_remain_distinct_from_direct_analysis(
    vehicle: str | None, version: tuple[int, int, int] | None, reason: str
) -> None:
    data = log([], [])
    data.vehicle_type, data.firmware_version = vehicle, version
    context = LogAnalysisContext(parameters={}, configuration_steps={})
    availability = PlaneAutotuneAvailabilityModel(data, context).check()
    assert availability.reason == reason
    assert availability.state == "info"
    assert not availability.issues
    direct = PlaneAutotuneAnalysis(data, context).analyse()
    assert not direct.available
    assert direct.reason == "Plane AUTOTUNE interpretation is unavailable for this firmware identity."
    assert not direct.outcomes


def test_diagnostics_retain_first_observed_order_without_dropping_observations() -> None:
    data = log(
        [
            (1, "Started autotune"),
            (2, "Autotuning roll"),
            (3, "Autotuning pitch"),
            (4, "Autotuning pitch"),
            (5, "Roll: Finished"),
            (5, "Roll: Finished"),
        ],
        [(2, 9), (3, 9), (1, 0), (2, 1), (0, 0)],
    )
    result = Detector.detect(data)
    assert result.issues == ["ATRP_INVALID_AXIS", "ATRP_INVALID_OR_DECREASING_TIME", "SELECTION_AMBIGUOUS"]
    assert len(result.sessions[0].axes[Axis.ROLL].milestones) == 2
    assert [event.ordinal for event in result.sessions[0].axes[Axis.ROLL].milestones] == [4, 5]
    assert [event.time_s for event in result.unassigned] == [1, 2, 0]


def test_repeated_build_qualifications_keep_first_observed_order() -> None:
    data = log([], [])
    data.firmware_version = (4, 7, 9)
    data.add_message_columns("VER", np.array([("ArduPlane V4.7.9-custom",)] * 3, dtype=[("FWS", "U100")]))
    assert Detector.detect(data).qualifications == [
        "FUTURE_47_PATCH_COMPATIBILITY_ASSUMED",
        "UNVERIFIED_PRERELEASE_OR_CUSTOM_BUILD",
    ]


def test_exact_refusal_alone_is_not_selection_or_partial_session_evidence() -> None:
    data = log([(1, "Autotuning not allowed in this mode!")], [])
    result = Detector.detect(data)
    assert not result.sessions
    assert not result.unassigned
    availability, analysis = integrated(data)
    assert analysis is not None
    assert availability.state == "info"
    assert not availability.issues
    assert not any("selection" in row.message.lower() for row in analysis.outcomes)


def test_refusal_inside_session_does_not_erase_selected_axes_or_milestones() -> None:
    result = Detector.detect(
        log(
            [
                (1, "Started autotune"),
                (1, "Autotuning roll"),
                (2, "Autotuning not allowed in this mode!"),
                (3, "Roll: Finished"),
                (4, "Stopped autotune"),
            ],
            [(2, 0)],
        )
    )
    assert result.sessions[0].selected_axes == (Axis.ROLL,)
    assert not result.sessions[0].selection_ambiguous
    assert len(result.sessions[0].axes[Axis.ROLL].milestones) == 1
    assert [event.kind for event in result.sessions[0].events] == ["start", "selection", "finished", "stop"]


@pytest.mark.parametrize(("state", "action"), [(0, 0), (0, 5), (1, 6), (2, 9), pytest.param(None, None, id="mixed")])
def test_atrp_state_and_action_do_not_establish_learning(state: int | None, action: int | None) -> None:
    data = log([(1, "Started autotune"), (4, "Stopped autotune")], [(2, 0), (2, 1), (3, 0)])
    schema = data.schemas["ATRP"]
    data.add_message_columns(
        "ATRP",
        np.array(
            [
                (2, 0, state if state is not None else 0, action if action is not None else 5),
                (2, 1, state if state is not None else 1, action if action is not None else 6),
                (3, 0, state if state is not None else 2, action if action is not None else 9),
            ],
            dtype=[("TimeUS", "f8"), ("Axis", "f8"), ("State", "i4"), ("Action", "i4")],
        ),
        schema,
    )
    result = Detector.detect(data)
    assert result.sessions[0].axes[Axis.ROLL].activity_count == 2
    assert result.sessions[0].axes[Axis.PITCH].activity_count == 1
    _, analysis = integrated(data)
    assert analysis is not None
    assert any(row.message == "Roll AUTOTUNE records observed; completion not confirmed." for row in analysis.outcomes)
    assert any(row.message == "Pitch AUTOTUNE records observed; completion not confirmed." for row in analysis.outcomes)
    assert not any("tuning activity" in row.message.lower() or "learning" in row.message.lower() for row in analysis.outcomes)


@pytest.mark.parametrize(("axis", "name"), [(0, "Roll"), (1, "Pitch"), (2, "Yaw")])
def test_boundary_records_retain_axis_without_claiming_session_ownership(axis: int, name: str) -> None:
    data = log([(1, "Started autotune"), (1, "Autotuning roll pitch yaw"), (3, "Stopped autotune")], [(3, axis), (3, axis)])
    result = Detector.detect(data)
    assert all(item.activity_count == 0 for item in result.sessions[0].axes.values())
    assert len(result.unassigned) == 2
    _, analysis = integrated(data)
    assert analysis is not None
    unassigned = [row for row in analysis.outcomes if row.source == "ATRP"]
    assert len(unassigned) == 1
    assert unassigned[0].message == f"{name} AUTOTUNE records observed without reliable session assignment."
    assert unassigned[0].group == "Unassigned evidence"
    assert unassigned[0].timestamp_us is None
    assert any(row.message == f"{name} selected; no AUTOTUNE records assigned to this session." for row in analysis.outcomes)


def test_invalid_stream_retains_all_known_axes_in_concise_unassigned_summaries() -> None:
    data = log(None, [(3, 0), (1, 1), (2, 0), (0, 2)])
    result = Detector.detect(data)
    assert [event.axis for event in result.unassigned] == [Axis.ROLL, Axis.PITCH, Axis.ROLL, Axis.YAW]
    _, analysis = integrated(data)
    assert analysis is not None
    rows = [row for row in analysis.outcomes if row.source == "ATRP"]
    assert [row.message.split()[0] for row in rows] == ["Roll", "Pitch", "Yaw"]
    assert all(row.severity == "informational" and row.group == "Unassigned evidence" for row in rows)


@pytest.mark.parametrize("times", [(10, 1, 2), (1, 1, 1), (1, 2, 3)])
def test_unassigned_msg_keeps_encounter_order_with_original_times(times: tuple[float, float, float]) -> None:
    # A backward clock invalidates ownership; monotonic orphan observations need no repair either.
    data = log([(times[0], "Yaw: Finished"), (times[1], "Roll: Finished"), (times[2], "Stopped autotune")], [])
    availability, analysis = integrated(data)
    assert analysis is not None
    rows = [row for row in analysis.outcomes if row.source == "MSG"]
    assert [row.timestamp_us for row in rows] == [t * 1e6 for t in times]
    assert "Yaw completion" in rows[0].message
    assert "Roll completion" in rows[1].message
    if times[1] < times[0]:
        assert any("invalid or backward times" in issue.message for issue in availability.issues)
        assert not any("invalid or backward times" in row.message for row in analysis.outcomes)


@pytest.mark.parametrize("numeric", [(4, 6, 3), (4, 8, 0), (5, 7, 2)])
def test_later_numeric_ver_conflict_is_rejected_despite_matching_labels(numeric: tuple[int, int, int]) -> None:
    data = log([(1, "Started autotune")], [])
    data.add_message_columns(
        "VER",
        np.array(
            [("ArduPlane V4.7.2", 4, 7, 2), ("ArduPlane V4.7.2", *numeric)],
            dtype=[("FWS", "U100"), ("Maj", "i4"), ("Min", "i4"), ("Pat", "i4")],
        ),
    )
    result = Detector.detect(data)
    assert not result.firmware_supported
    assert not result.sessions
    assert result.issues == ["CONFLICTING_FIRMWARE_IDENTITY"]
    context = LogAnalysisContext(parameters={}, configuration_steps={})
    assert not PlaneAutotuneAvailabilityModel(data, context).check().available
    assert not PlaneAutotuneAnalysis(data, context).analyse().outcomes


@pytest.mark.parametrize("with_ver", [False, True])
@pytest.mark.parametrize("identity", ["ArduPlane V4.6.3", "ArduCopter V4.7.2", "ArduPlane V4.7.0-beta7 (97775f82)"])
def test_conflicting_msg_identity_is_rejected(with_ver: bool, identity: str) -> None:
    data = log([(0, "ArduPlane V4.7.2"), (1, identity), (2, "Started autotune")], [])
    if with_ver:
        data.add_message_columns("VER", np.array([("ArduPlane V4.7.2",)], dtype=[("FWS", "U100")]))
    result = Detector.detect(data)
    assert not result.firmware_supported
    assert not result.sessions
    assert result.issues == ["CONFLICTING_FIRMWARE_IDENTITY"]


@pytest.mark.parametrize("numeric", [(4, 7, math.nan), (4.5, 7, 2), (-1, 7, 2), (256, 7, 2)])
def test_invalid_numeric_fields_are_unknown_rather_than_version_contradictions(numeric: tuple[float, float, float]) -> None:
    data = log([(1, "Started autotune")], [])
    data.add_message_columns(
        "VER", np.array([("ArduPlane V4.7.2", *numeric)], dtype=[("FWS", "U100"), ("Maj", "f8"), ("Min", "f8"), ("Pat", "f8")])
    )
    assert Detector.detect(data).firmware_supported
    assert not Detector.detect(data).issues


@pytest.mark.parametrize(
    "text",
    [
        "ArduPlane V4.7.2",
        "ArduPlane V4.7.2 (abcdef12)",
        "ArduPlane V4.7.2 [ArduPlane V4.7.2 (abcdef12)]",
        "Debug: ArduPlane V4.6.3",
        "ArduPlane V4.6.3 is mentioned in this unrelated note",
        "Vendor Build [ArduPlane V4.6.3]",
        "ArduPlane V4.6.3 [debug]",
    ],
)
def test_consistent_and_unrecognized_msg_text_does_not_invent_conflicts(text: str) -> None:
    data = log([(0, text), (1, "Started autotune"), (3, "Stopped autotune")], [])
    data.add_message_columns(
        "VER",
        np.array(
            [("ArduPlane V4.7.2 (abcdef12)", 4, 7, 2), ("ArduPlane V4.7.2", 4, 7, 2)],
            dtype=[("FWS", "U100"), ("Maj", "i4"), ("Min", "i4"), ("Pat", "i4")],
        ),
    )
    result = Detector.detect(data)
    assert result.firmware_supported
    assert not result.qualifications
    assert len(result.sessions) == 1


def test_recognized_complete_custom_banner_with_conflicting_original_is_rejected() -> None:
    data = log([(0, "ArduPlane V4.7.2 [ArduPlane V4.6.3 (abcdef12)]"), (1, "Started autotune")], [])
    assert not Detector.detect(data).firmware_supported


def test_missing_numeric_fields_preserve_stable_build_qualification_policy() -> None:
    data = log([(1, "Started autotune")], [])
    data.add_message_columns("VER", np.array([("ArduPlane V4.7.2", 4)], dtype=[("FWS", "U100"), ("Maj", "i4")]))
    assert Detector.detect(data).firmware_supported
    assert not Detector.detect(data).qualifications


def test_backward_session_messages_render_in_logged_order_without_invented_ownership() -> None:
    data = log([(10, "Started autotune"), (1, "Roll: Finished"), (2, "Stopped autotune")], [])
    result = Detector.detect(data)
    assert not result.sessions
    _, analysis = integrated(data)
    assert analysis is not None
    rows = [row for row in analysis.outcomes if row.source == "MSG"]
    assert [row.timestamp_us for row in rows] == [10e6, 1e6, 2e6]
    assert [row.message for row in rows] == [
        "Unassigned observation: AUTOTUNE started.",
        "Unassigned observation: Roll completion milestone observed.",
        "Unassigned observation: AUTOTUNE stopped.",
    ]
    assert all(row.group == "Unassigned evidence" for row in rows)


@pytest.mark.parametrize("kind", ["missing-axis", "invalid-axis", "invalid-time"])
def test_present_but_uninterpretable_atrp_is_not_reported_as_absent(kind: str) -> None:
    data = log([(1, "Ordinary flight message")], [(2, 7)])
    if kind == "missing-axis":
        data.add_message_columns("ATRP", np.array([(2,)], dtype=[("TimeUS", "f8")]))
    elif kind == "invalid-time":
        data = log([(1, "Ordinary flight message")], [(math.nan, 0)])
    availability, analysis = integrated(data)
    assert analysis is not None
    assert availability.issues
    assert analysis.reason == "AUTOTUNE records are present but could not be interpreted."
    assert "No AUTOTUNE records" not in analysis.reason
    assert not Detector.detect(data).sessions


@pytest.mark.parametrize("empty", [False, True])
def test_missing_field_diagnostic_survives_info_result_without_atrp_records(empty: bool) -> None:
    data = log([(1, "Ordinary message")], None)
    if empty:
        data.add_message_columns("ATRP", np.array([], dtype=[("TimeUS", "f8")]))
    availability, analysis = integrated(data)
    assert analysis is not None
    assert availability.state == "info"
    assert not availability.issues
    assert any("Axis AUTOTUNE records are unavailable" in row.message for row in analysis.outcomes)
    assert all(row.severity == "informational" for row in analysis.outcomes)
    assert "No AUTOTUNE records" in analysis.reason


@pytest.mark.parametrize(
    ("label", "conflict"),
    [
        ("ArduPlane V4.7", False),
        ("ArduPlane V4.7 (abcdef12)", False),
        ("ArduPlane V4.6 (abcdef12)", True),
        ("ArduCopter V4.7", True),
        ("ArduPlane V4.7 [ArduPlane V4.6]", True),
        ("ArduWidget V1.2.3", False),
        ("ArduPlaneExtra V1.2.3", False),
        ("Debug ArduPlane V4.6", False),
    ],
)
def test_patchless_msg_compares_only_available_identity_components(label: str, conflict: bool) -> None:
    data = log([(0, label), (1, "Started autotune")], [])
    assert Detector.detect(data).firmware_supported is not conflict


@pytest.mark.parametrize(
    ("label", "conflict"),
    [
        ("ArduPlane V4.7", False),
        ("ArduPlane V4.6", True),
        ("ArduCopter V4.7", True),
        ("ArduWidget V1.2.3", False),
    ],
)
def test_patchless_ver_labels_do_not_invent_a_missing_patch_conflict(label: str, conflict: bool) -> None:
    data = log([(1, "Started autotune")], [])
    data.add_message_columns("VER", np.array([(label,)], dtype=[("FWS", "U100")]))
    assert Detector.detect(data).firmware_supported is not conflict


def test_patchless_ver_without_independent_patch_preserves_build_qualification() -> None:
    data = log([(1, "Started autotune")], [])
    data.add_message_columns("VER", np.array([("ArduPlane V4.7",)], dtype=[("FWS", "U100")]))
    evidence = Detector.detect(data)
    assert evidence.firmware_supported
    assert evidence.qualifications == ["BUILD_IDENTITY_UNAVAILABLE"]
    assert len(evidence.sessions) == 1


@pytest.mark.parametrize(
    ("vehicle", "version", "label"),
    [
        ("ArduCopter", (4, 7, 4), "ArduCopter V4.7.4"),
        ("ArduPlane", (4, 8, 4), "ArduPlane V4.8.4"),
    ],
)
def test_unsupported_firmware_does_not_receive_future_plane_patch_qualification(
    vehicle: str, version: tuple[int, int, int], label: str
) -> None:
    data = log([(1, "Started autotune")], [])
    data.vehicle_type = vehicle
    data.firmware_version = version
    data.add_message_columns("VER", np.array([(label,)], dtype=[("FWS", "U100")]))
    evidence = Detector.detect(data)
    assert not evidence.firmware_supported
    assert "UNSUPPORTED_OR_UNIDENTIFIED_FIRMWARE" in evidence.issues
    assert "FUTURE_47_PATCH_COMPATIBILITY_ASSUMED" not in evidence.qualifications
    assert not evidence.sessions


@pytest.mark.parametrize("patch", [4, 5])
def test_report_counts_each_availability_limitation_once(patch: int) -> None:

    data = log([(1, "Started autotune"), (3, "Stopped autotune")], [(2, 0)])
    data.firmware_version = (4, 7, patch)
    data.add_message_columns("VER", np.array([(f"ArduPlane V4.7.{patch}",)], dtype=[("FWS", "U100")]))
    summary = analyze_log(
        data,
        LogAnalysisContext(parameters={}, configuration_steps={}),
        [(PlaneAutotuneAvailabilityModel, PlaneAutotuneAnalysis)],
    )
    assert summary.availability_results[-1].issues
    assert build_report_status(summary).problem_count == sum(len(item.issues) for item in summary.availability_results)
    assert all(row.severity == "informational" for row in summary.analysis_results[0].outcomes)
    firmware_limit = "AUTOTUNE analysis has not yet been verified against this firmware version."
    assert [issue.message for issue in summary.availability_results[-1].issues] == [firmware_limit]
    assert not any(firmware_limit == row.message for row in summary.analysis_results[0].outcomes)
    assert any("Completion milestones do not establish" in row.message for row in summary.analysis_results[0].outcomes)


@pytest.mark.parametrize("reverse", [False, True])
def test_mixed_precision_msg_banners_do_not_treat_parser_patch_zero_as_evidence(reverse: bool) -> None:
    banners = ["ArduPlane V4.7", "ArduPlane V4.7.2"]
    if reverse:
        banners.reverse()
    data = log([(0, banners[0]), (1, banners[1]), (2, "Started autotune")], [])
    data.firmware_version = (4, 7, 2 if reverse else 0)
    assert Detector.detect(data).firmware_supported
    data.add_message_columns(
        "MSG", np.array([(0, "ArduPlane V4.7.1"), (1, "ArduPlane V4.7.2")], dtype=[("TimeUS", "f8"), ("Message", "U100")])
    )
    assert not Detector.detect(data).firmware_supported


def test_empty_atrp_does_not_claim_axis_records_available() -> None:
    availability, analysis = integrated(log([(1, "Started autotune"), (2, "Stopped autotune")], []))
    assert analysis is not None
    assert "no axis records observed" in availability.reason


def test_msg_without_time_is_unevaluable_instead_of_absent() -> None:
    data = log([], [])
    data.add_message_columns("MSG", np.array([("Started autotune",)], dtype=[("Message", "U100")]))
    _, analysis = integrated(data)
    assert analysis is not None
    assert analysis.reason == "AUTOTUNE session evidence could not be evaluated."
