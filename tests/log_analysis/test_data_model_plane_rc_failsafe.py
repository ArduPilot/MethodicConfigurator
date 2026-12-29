#!/usr/bin/env python3
"""
Behavioral evidence contracts for Plane RC failsafe detection.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2026 Donald Smith

SPDX-License-Identifier: GPL-3.0-or-later
"""

import numpy as np
import pytest

from ardupilot_methodic_configurator.log_analysis.data_model_log_data import LogData, MessageSchema
from ardupilot_methodic_configurator.log_analysis.data_model_parameter_history import ParameterChange, ParameterHistory
from ardupilot_methodic_configurator.log_analysis.data_model_plane_rc_failsafe import (
    EvidenceState,
    PlaneRCFailsafeDetector,
    PlaneRCFailsafeEvidence,
)


def schema(source: str, fields: tuple[str, ...], scale: float | None = 1.0) -> MessageSchema:
    return MessageSchema(
        source,
        1,
        1,
        "Q" * len(fields),
        list(fields),
        ["s"] * len(fields),
        ["s"] * len(fields),
        [scale] * len(fields),
        [False] * len(fields),
    )


def log(
    flags: tuple[float, ...] = (1, 2, 1),
    messages: tuple[tuple[float, str], ...] = (
        (1.2, "RC Short Failsafe: switched to Circle"),
        (1.8, "RC Short Failsafe Cleared"),
    ),
    modes: tuple[tuple[float, float, float], ...] = ((1.1, 1, 3),),
) -> LogData:
    data = LogData(vehicle_type="ArduPlane", firmware_version=(4, 7, 1))
    rows = np.array(list(enumerate(flags)), dtype=[("TimeUS", "f8"), ("Flags", "f8")])
    data.add_message_columns("RCI2", rows, schema("RCI2", ("TimeUS", "Flags")))
    data.add_message_columns(
        "MSG", np.array(list(messages), dtype=[("TimeUS", "f8"), ("Message", "U128")]), schema("MSG", ("TimeUS", "Message"))
    )
    data.add_message_columns(
        "MODE",
        np.array(list(modes), dtype=[("TimeUS", "f8"), ("ModeNum", "f8"), ("Rsn", "f8")]),
        schema("MODE", ("TimeUS", "ModeNum", "Rsn")),
    )
    data.schemas["PARM"] = schema("PARM", ("TimeUS", "Value"))
    data.parameter_history = ParameterHistory({"FS_SHORT_ACTN": 1.0, "FS_LONG_ACTN": 1.0, "Q_ENABLE": 0.0})
    return data


def detect(data: LogData) -> PlaneRCFailsafeEvidence:
    assert data.parameter_history is not None
    return PlaneRCFailsafeDetector.detect(data, data.parameter_history)


def test_records_are_independent_and_configuration_is_logged() -> None:
    data = log()
    before = data.get_field("RCI2", "Flags").copy()
    result = detect(data)
    assert result.supported
    assert len(result.intervals) == len(result.stages) == 1
    assert result.intervals[0].elapsed_s == 1
    assert not result.intervals[0].continuity_uncertain
    assert result.stages[0].clear is not None
    assert any(a.mode is not None and a.configuration_stable for a in result.associations)
    assert any(c.name == "FS_SHORT_ACTN" and c.value == 1 for c in result.configuration)
    np.testing.assert_equal(data.get_field("RCI2", "Flags"), before)


@pytest.mark.parametrize("unknown", [0, 3])
def test_endpoint_elapsed_is_not_continuous_duration(unknown: int) -> None:
    result = detect(log((1, 2, unknown, 1)))
    span = result.intervals[0]
    assert span.elapsed_s == 2
    assert span.continuity_uncertain
    assert span.uncertain_states[0].value == unknown
    assert span.recovery is not None


def test_malformed_flags_break_pairing_but_preserve_subsequent_evidence() -> None:
    result = detect(log((1, 2, float("nan"), 2, 1, 2, 1)))
    assert len(result.intervals) == 2
    assert result.intervals[0].barrier
    assert result.intervals[0].elapsed_s is None
    assert result.intervals[1].elapsed_s == 1
    assert any(e.kind == "malformed" for e in result.streams[0].observations)


def test_startup_and_open_intervals_never_invent_recovery() -> None:
    result = detect(log((2, 2, 1, 2)))
    assert len(result.intervals) == 1
    assert result.intervals[0].start.ordinal == 3
    assert result.intervals[0].recovery is None
    assert len(result.streams[0].observations) == 3


@pytest.mark.parametrize(("scale", "applied", "expected"), [(1e-6, False, 1e-6), (1e-6, True, 1.0), (1.0, False, 1.0)])
def test_schema_scaled_timestamps_are_not_scaled_twice(scale: float, applied: bool, expected: float) -> None:
    data = log()
    data.schemas["RCI2"].multipliers[0] = scale
    data.schemas["RCI2"].multipliers_applied_at_ingest[0] = applied
    assert detect(data).intervals[0].start.time_s == expected


@pytest.mark.parametrize("source", ["RCI2", "MSG", "MODE"])
def test_missing_scaling_preserves_observations_without_ownership(source: str) -> None:
    data = log()
    data.schemas[source].multipliers[0] = None
    result = detect(data)
    stream = next(s for s in result.streams if s.source == source)
    assert stream.observations
    assert not stream.chronological
    assert all(e.time_s is None for e in stream.observations)
    assert f"{source}_TIME_UNQUALIFIED" in result.diagnostics


def test_backward_msg_order_remains_encounter_order() -> None:
    result = detect(log(messages=((4, "RC Short Failsafe On"), (2, "RC Short Failsafe Cleared"))))
    assert [e.time_s for e in result.streams[1].observations] == [4, 2]
    assert not result.stages
    assert result.intervals


def test_untimed_text_is_not_absent() -> None:
    data = log()
    data.add_message_columns("MSG", np.array([("RC Short Failsafe On",)], dtype=[("Message", "U80")]))
    result = detect(data)
    assert result.streams[1].observations[0].kind == "short_on"
    assert result.streams[1].observations[0].time_s is None
    assert not result.stages


@pytest.mark.parametrize(
    ("flags", "state"),
    [
        ((), EvidenceState.EMPTY),
        ((float("nan"),), EvidenceState.UNINTERPRETABLE),
        ((1, float("nan")), EvidenceState.PARTIAL),
        ((1,), EvidenceState.USABLE),
    ],
)
def test_row_coverage_distinguishes_absence_and_uninterpretable(flags: tuple[float, ...], state: EvidenceState) -> None:
    assert detect(log(flags)).streams[0].state == state


def test_message_only_clearances_and_repeated_onsets_are_preserved() -> None:
    result = detect(
        log(
            (),
            (
                (0, "RC Short Failsafe Cleared"),
                (1, "RC Short Failsafe On"),
                (2, "RC Short Failsafe On"),
                (3, "RC Short Failsafe Cleared"),
            ),
        )
    )
    assert len(result.streams[1].observations) == 4
    assert len(result.stages) == 2
    assert all(s.ambiguous and s.clear is None for s in result.stages)
    assert not result.intervals


def test_long_progression_is_not_synthetic_short_clear() -> None:
    result = detect(
        log(
            messages=(
                (1, "RC Short Failsafe On"),
                (2, "RC Long Failsafe On: switched to RTL"),
                (3, "RC Long Failsafe Cleared"),
            )
        )
    )
    assert result.stages[0].promoted_by == result.stages[1].onset
    assert result.stages[0].clear is None
    assert result.stages[1].clear is not None


@pytest.mark.parametrize(
    ("message", "kind"),
    [
        ("GCS Failsafe On: switched to RTL", None),
        ("Autotuning not allowed in this mode!", None),
        ("RC Long Failsafe On: switched to ", "malformed"),
        ("RC Long Failsafe On: switched to FutureMode", "long_on"),
    ],
)
def test_exact_message_families_do_not_overclaim(message: str, kind: str | None) -> None:
    events = detect(log(messages=((1, message),))).streams[1].observations
    assert [e.kind for e in events] == ([] if kind is None else [kind])


@pytest.mark.parametrize(
    "banners", [("ArduPlane V4.7", "ArduPlane V4.7.2"), ("ArduPlane V4.7.2", "ArduPlane V4.7"), ("ArduPlane V4.7",)]
)
def test_partial_raw_identity_is_not_synthetic_patch_zero(banners: tuple[str, ...]) -> None:
    result = detect(log(messages=tuple((float(i), s) for i, s in enumerate(banners))))
    assert result.supported
    assert result.version is not None
    assert result.version[2] == (2 if len(banners) == 2 else None)


@pytest.mark.parametrize("banner", ["ArduPlane V4.6", "ArduCopter V4.7"])
def test_explicit_identity_conflicts_are_rejected(banner: str) -> None:
    result = detect(log(messages=((0, "ArduPlane V4.7.2"), (1, banner))))
    assert not result.supported
    assert "IDENTITY_CONFLICT" in result.diagnostics


@pytest.mark.parametrize("version", [(4, 7, 0), (4, 7, 1), (4, 7, 2), (4, 7, 3), (4, 7, 4), (4, 6, 9)])
def test_family_gate_and_future_patch_qualification(version: tuple[int, int, int]) -> None:
    data = log()
    data.firmware_version = version
    result = detect(data)
    assert result.supported == (version[:2] == (4, 7))
    assert ("FUTURE_PATCH_ASSUMED" in result.qualifications) == (version == (4, 7, 4))


@pytest.mark.parametrize("reason", [1, 4, 5, 48])
def test_other_mode_reasons_do_not_corroborate_stage(reason: int) -> None:
    result = detect(log(modes=((1.1, 1, reason),)))
    assert not any(a.mode is not None for a in result.associations)
    assert result.streams[2].observations[0].reason == reason


def test_equal_time_mode_and_onset_never_establish_handler_order() -> None:
    assert not any(a.mode is not None for a in detect(log(modes=((1.2, 1, 3),))).associations)


def test_parameter_ties_and_between_action_changes_are_qualified() -> None:
    data = log()
    data.parameter_history = ParameterHistory({}, {"FS_SHORT_ACTN": (ParameterChange(1.2, 2.0),)})
    result = detect(data)
    assert any(c.name == "FS_SHORT_ACTN" and c.ambiguous for c in result.configuration)
    assert not any(a.configuration_stable for a in result.associations if a.mode is not None)


def test_absent_history_and_invalid_parameter_clock_do_not_backfill() -> None:
    data = log()
    data.schemas["PARM"].multipliers[0] = None
    assert all(not c.time_qualified for c in detect(data).configuration)
    data = log()
    result = PlaneRCFailsafeDetector.detect(data, ParameterHistory({"FS_SHORT_ACTN": 99.0}))
    assert not result.configuration
    assert "PARAMETER_HISTORY_CONFLICT" in result.diagnostics


def test_missing_stream_does_not_suppress_other_sources() -> None:
    data = LogData(vehicle_type="ArduPlane", firmware_version=(4, 7, 3))
    result = PlaneRCFailsafeDetector.detect(data, ParameterHistory())
    assert result.supported
    assert all(s.state is EvidenceState.ABSENT for s in result.streams)


def test_malformed_mode_and_reused_response_cannot_corroborate() -> None:
    result = detect(log(modes=((1.1, float("nan"), 3),)))
    assert not any(a.mode is not None for a in result.associations)
    result = detect(
        log(
            (1, 2, 2, 2, 2, 2, 2, 1),
            ((2, "RC Short Failsafe On"), (3, "RC Short Failsafe Cleared"), (6, "RC Short Failsafe On")),
            ((1.5, 1, 3),),
        )
    )
    matches = [a for a in result.associations if a.mode is not None]
    assert len(matches) == 1
    assert matches[0].observation.time_s == 2


def test_long_handler_cannot_take_mode_from_another_input_interval() -> None:
    result = detect(
        log(
            (1, 2, 2, 1, 1, 2, 2, 2, 1),
            ((2, "RC Short Failsafe On"), (6, "RC Long Failsafe On: switched to RTL")),
            ((4, 11, 3),),
        )
    )
    assert not any(a.mode is not None for a in result.associations)


@pytest.mark.parametrize("time", [1.0, 1.05, 1.1, 1.2])
def test_setting_changes_anywhere_in_handler_window_preclude_stability(time: float) -> None:
    data = log()
    data.parameter_history = ParameterHistory(
        {"FS_SHORT_ACTN": 1.0, "Q_ENABLE": 0.0}, {"FS_SHORT_ACTN": (ParameterChange(time, 2.0),)}
    )
    assert not any(a.configuration_stable for a in detect(data).associations)


def test_clock_jump_preserves_later_individually_valid_same_value_rows() -> None:
    data = log((1, 1, 1))
    data.add_message_columns("RCI2", np.array([(3, 1), (1, 1), (2, 1)], dtype=[("TimeUS", "f8"), ("Flags", "f8")]))
    stream = detect(data).streams[0]
    assert [e.time_s for e in stream.observations] == [3, 1, 2]
    assert not stream.chronological


def test_schema_without_materialized_rows_is_empty_not_absent() -> None:
    data = log()
    data.schemas["ARM"] = schema("ARM", ("TimeUS", "ArmState"))
    assert detect(data).streams[3].state is EvidenceState.EMPTY


@pytest.mark.parametrize("reason", [float("nan"), 0.5])
def test_uninterpretable_mode_reason_is_not_usable(reason: float) -> None:
    stream = detect(log(modes=((1.1, 1, reason),))).streams[2]
    assert stream.state is EvidenceState.UNINTERPRETABLE
    assert stream.observations[0].value == 1


def test_explicit_numeric_patch_zero_conflicts_with_patch_two() -> None:
    data = log(messages=((0, "ArduPlane V4.7.2"),))
    data.add_message_columns(
        "VER", np.array([("ArduPlane V4.7", 4, 7, 0)], dtype=[("FWS", "U40"), ("Maj", "u1"), ("Min", "u1"), ("Pat", "u1")])
    )
    assert not detect(data).supported


@pytest.mark.parametrize("name", ["FS_SHORT_ACTN", "FS_LONG_ACTN"])
def test_unknown_setting_is_raw_context_not_known_action(name: str) -> None:
    data = log()
    data.parameter_history = ParameterHistory({name: 99.0, "Q_ENABLE": 0.0})
    result = detect(data)
    settings = [c for c in result.configuration if c.name == name]
    assert settings
    assert all(c.value is None and c.raw_value == "99.0" for c in settings)
    assert not any(a.configuration_stable for a in result.associations)


def test_empty_format_preserves_field_coverage_independently() -> None:
    data = LogData(vehicle_type="ArduPlane", firmware_version=(4, 7, 3))
    data.schemas["MSG"] = schema("MSG", ("TimeUS",))
    result = PlaneRCFailsafeDetector.detect(data, ParameterHistory())
    assert result.streams[1].state is EvidenceState.EMPTY
    assert result.streams[1].schema_present
    assert not result.streams[1].required_fields_present
    assert "MSG_FIELDS_MISSING" in result.diagnostics


def test_unreadable_text_is_not_a_valid_no_event_stream() -> None:
    data = log()
    data.add_message_columns("MSG", np.array([(1, 123)], dtype=[("TimeUS", "f8"), ("Message", "f8")]))
    result = detect(data)
    assert result.streams[1].state is EvidenceState.UNINTERPRETABLE
    assert result.streams[1].observations[0].kind == "malformed"


def test_short_entry_during_uncleared_long_is_ambiguous() -> None:
    result = detect(log(messages=((1, "RC Long Failsafe On: switched to RTL"), (2, "RC Short Failsafe On"))))
    assert all(s.ambiguous for s in result.stages)


@pytest.mark.parametrize("boundary", [1.0, 1.2])
def test_competing_boundary_mode_cannot_manufacture_unique_handler(boundary: float) -> None:
    result = detect(log(modes=((1.1, 1, 3), (boundary, 11, 3))))
    assert not any(a.mode is not None for a in result.associations)
    assert len(result.streams[2].observations) == 2


def test_quadplane_two_is_valid_context_without_conventional_assessment() -> None:
    data = log()
    data.parameter_history = ParameterHistory({"Q_ENABLE": 2.0, "FS_SHORT_ACTN": 1.0})
    result = detect(data)
    assert any(c.name == "Q_ENABLE" and c.value == 2 for c in result.configuration)
    assert not any(a.configuration_stable for a in result.associations)
