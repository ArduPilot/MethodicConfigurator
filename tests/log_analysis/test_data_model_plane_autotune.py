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


def log(messages=None, activity=None, *, raw=False) -> LogData:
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
    original = data.get_message_columns("ATRP").copy()
    result = Detector.detect(data)
    session = result.sessions[0]
    assert session.termination is Termination.STOP_OBSERVED
    assert session.selected_axes == (Axis.ROLL, Axis.PITCH, Axis.YAW)
    assert session.axes[Axis.ROLL].activity_count == 1
    assert session.axes[Axis.ROLL].milestones == []
    assert session.axes[Axis.PITCH].milestones[0].time_s == 3
    assert session.axes[Axis.YAW].activity_count == 0
    np.testing.assert_array_equal(data.get_message_columns("ATRP"), original)


@pytest.mark.parametrize(("activity", "count", "state"), [(None, None, EvidenceState.MISSING), ([], 0, EvidenceState.VALID)])
def test_missing_activity_differs_from_no_observations(activity, count, state) -> None:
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
def test_invalid_message_time_cannot_invent_session_ownership(times) -> None:
    result = Detector.detect(log([(times[0], "Started autotune"), (times[1], "Roll: Finished")], [(1.5, 0)]))
    assert result.message_state is EvidenceState.INVALID
    assert not result.sessions
    assert result.unassigned


@pytest.mark.parametrize("activity", [[(2, 0), (1, 0)], [(math.nan, 0)], [(2, 0.5)], [(2, 3)]])
def test_invalid_activity_does_not_erase_valid_completion(activity) -> None:
    result = Detector.detect(log([(0, "Started autotune"), (3, "Roll: Finished")], activity))
    assert result.activity_state is EvidenceState.INVALID
    assert result.sessions[0].axes[Axis.ROLL].activity_count is None
    assert len(result.sessions[0].axes[Axis.ROLL].milestones) == 1


@pytest.mark.parametrize("raw", [False, True])
def test_schema_scaled_time_and_duplicate_activity_are_not_rejected(raw) -> None:
    result = Detector.detect(log([(1, "Started autotune"), (3, "Stopped autotune")], [(2, 0), (2, 0)], raw=raw))
    assert result.sessions[0].start.time_s == 1
    assert result.sessions[0].end.time_s == 3
    assert result.sessions[0].axes[Axis.ROLL].activity_count == 2
    assert result.activity_state is EvidenceState.VALID


@pytest.mark.parametrize("patch", [0, 1, 2, 3, 4])
def test_family_gate_does_not_require_patch_allowlist(patch) -> None:
    data = log([], [])
    data.firmware_version = (4, 7, patch)
    result = Detector.detect(data)
    assert result.firmware_supported
    assert ("FUTURE_47_PATCH_COMPATIBILITY_ASSUMED" in result.qualifications) == (patch > 3)


@pytest.mark.parametrize(
    ("vehicle", "version"),
    [("ArduCopter", (4, 7, 0)), ("ArduPlane", None), (None, (4, 7, 0)), ("ArduPlane", (4, 6, 3)), ("ArduPlane", (4, 8, 0))],
)
def test_unsupported_identity_does_not_produce_interpreted_sessions(vehicle, version) -> None:
    data = log([(1, "Started autotune")], [])
    data.vehicle_type, data.firmware_version = vehicle, version
    result = Detector.detect(data)
    assert not result.firmware_supported
    assert not result.sessions


@pytest.mark.parametrize("selection", ["Autotuning roll pitch", "Autotuning pitch roll"])
def test_reordered_equivalent_selection_is_not_a_conflict(selection) -> None:
    result = Detector.detect(log([(1, "Started autotune"), (1, "Autotuning roll pitch"), (2, selection)], []))
    assert not result.sessions[0].selection_ambiguous


@pytest.mark.parametrize("text", ["Autotuning yaw", "Autotuning roll roll", "Autotuning invalid"])
def test_conflicting_or_invalid_selection_stays_unknown(text) -> None:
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
def test_build_qualification_and_conflicting_identity(label, supported, qualified) -> None:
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
    original = data.get_message_columns("MSG").copy()
    availability, analysis = integrated(data)
    assert availability.available
    assert availability.issues == []
    assert availability.name == analysis.name == "Plane AUTOTUNE Analysis"
    assert availability.state == "info"
    timed = [row for row in analysis.outcomes if row.timestamp_us is not None]
    assert [row.timestamp_us for row in timed] == [1e6, 3e6, 4e6, 5e6, 6e6]
    assert all(row.group == "Session 1" and row.severity == "informational" for row in timed)
    assert sum("Roll completion milestone" in row.message for row in timed) == 2
    assert any("Yaw selected; no tuning activity" in row.message for row in analysis.outcomes)
    assert all(row.suggested_value is None and row.param_name is None for row in analysis.outcomes)
    assert all("success" not in row.message.lower() and "failed" not in row.message.lower() for row in analysis.outcomes)
    np.testing.assert_array_equal(data.get_message_columns("MSG"), original)


@pytest.mark.parametrize("activity", [None, []])
def test_open_session_preserves_milestones_and_distinguishes_missing_activity(activity) -> None:
    availability, analysis = integrated(log([(1, "Started autotune"), (2, "Roll: Finished")], activity))
    assert availability.available
    assert any(row.timestamp_us == 2e6 and "completion milestone" in row.message for row in analysis.outcomes)
    stop = next(row for row in analysis.outcomes if "stop was not observed" in row.message)
    assert stop.severity == "warning"
    assert stop.timestamp_us is None
    assert stop.end_timestamp_us is None
    assert any("activity data is unavailable" in row.message for row in analysis.outcomes) is (activity is None)


@pytest.mark.parametrize(
    ("messages", "activity", "available"),
    [(None, None, False), ([], [], True), (None, [(2, 0)], True), ([(1, "Roll: Finished")], None, True)],
)
def test_availability_distinguishes_no_evidence_no_activity_and_partial_evidence(messages, activity, available) -> None:
    availability, analysis = integrated(log(messages, activity))
    assert availability.available is available
    if available:
        assert analysis is not None
        if messages == [] and activity == []:
            assert "No AUTOTUNE activity" in analysis.reason
        elif messages is None:
            assert "no session boundaries" in analysis.reason
            assert all(row.group != "Session 1" for row in analysis.outcomes)
        else:
            assert any("Unassigned observation: Roll completion" in row.message for row in analysis.outcomes)


def test_repeated_diagnostics_are_aggregated_and_never_severe() -> None:
    availability, analysis = integrated(
        log([(1, "Started autotune"), (3, "Stopped autotune")], [(1, 0), (1, 1), (3, 0), (3, 1)])
    )
    assert sum("session boundaries cannot" in issue.message for issue in availability.issues) == 1
    assert sum("session boundaries cannot" in row.message for row in analysis.outcomes) == 1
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
def test_out_of_scope_vehicle_or_firmware_is_not_a_problem_warning(vehicle, version) -> None:
    data = log([], [])
    data.vehicle_type, data.firmware_version = vehicle, version
    availability, analysis = integrated(data)
    assert not availability.available
    assert availability.state == "info"
    assert not availability.issues
    assert analysis is None


def test_no_tuning_messages_without_activity_telemetry_is_normal() -> None:
    availability, analysis = integrated(log([(1, "Ordinary flight message")], None))
    assert availability.available
    assert availability.state == "info"
    assert not availability.issues
    assert "No AUTOTUNE activity" in availability.reason
    assert "No AUTOTUNE activity" in analysis.reason
    assert all(row.severity == "informational" for row in analysis.outcomes)


@pytest.mark.parametrize(
    ("vehicle", "version", "reason"),
    [
        ("ArduCopter", (4, 7, 0), "Plane AUTOTUNE Analysis does not apply to this vehicle."),
        ("ArduPlane", (4, 6, 3), "Plane AUTOTUNE Analysis currently supports ArduPlane 4.7.x only."),
    ],
)
def test_exclusion_reasons_remain_distinct_from_direct_analysis(vehicle, version, reason) -> None:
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
