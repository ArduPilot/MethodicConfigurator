#!/usr/bin/env python3
"""
Flat Plane RC failsafe reports and registry behavior.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2026 Donald Smith

SPDX-License-Identifier: GPL-3.0-or-later
"""

import json
from dataclasses import asdict

from test_data_model_plane_rc_failsafe import log

from ardupilot_methodic_configurator.log_analysis.data_model_availability_plane_rc_failsafe import (
    PlaneRCFailsafeAnalysis,
    PlaneRCFailsafeAvailabilityModel,
)
from ardupilot_methodic_configurator.log_analysis.data_model_log_analysis import LOG_ANALYSIS_SUBSYSTEMS
from ardupilot_methodic_configurator.log_analysis.data_model_log_analysis_context import LogAnalysisContext
from ardupilot_methodic_configurator.log_analysis.data_model_log_availability import LogAvailabilityState
from ardupilot_methodic_configurator.log_analysis.data_model_log_data import LogData
from ardupilot_methodic_configurator.log_analysis.data_model_parameter_history import ParameterChange, ParameterHistory


def context(data: LogData) -> LogAnalysisContext:
    return LogAnalysisContext(
        parameters={}, configuration_steps={}, parameter_history=data.parameter_history or ParameterHistory()
    )


def test_flat_report_is_serializable_and_has_no_recommendations() -> None:
    data = log()
    result = PlaneRCFailsafeAnalysis(data, context(data)).analyse()
    assert result.available
    json.dumps(asdict(result), allow_nan=False)
    assert all(r.suggested_value is None and r.param_name is None for r in result.outcomes)
    times = [r.timestamp_us for r in result.outcomes if r.timestamp_us is not None]
    assert times == sorted(times)
    assert any(r.source == "MODE" for r in result.outcomes)
    assert any(s.key == "plane_rc_failsafe" for s in LOG_ANALYSIS_SUBSYSTEMS)


def test_clean_no_event_is_info_without_issues() -> None:
    data = log((1,), (), ((0, 0, 1),))
    availability = PlaneRCFailsafeAvailabilityModel(data, context(data)).check()
    assert availability.state == LogAvailabilityState.INFO
    assert not availability.issues
    assert "No RC failsafe" in PlaneRCFailsafeAnalysis(data, context(data)).analyse().reason


def test_uninterpretable_input_not_a_false_no_event() -> None:
    data = log((float("nan"),), (), ())
    availability = PlaneRCFailsafeAvailabilityModel(data, context(data)).check()
    result = PlaneRCFailsafeAnalysis(data, context(data)).analyse()
    assert availability.state == LogAvailabilityState.WARNING
    assert availability.issues
    assert not result.available


def test_nonplane_is_an_ordinary_skip() -> None:
    data = log()
    data.vehicle_type = "ArduCopter"
    availability = PlaneRCFailsafeAvailabilityModel(data, context(data)).check()
    assert not availability.available
    assert availability.state == LogAvailabilityState.INFO
    assert not availability.issues
    assert not PlaneRCFailsafeAnalysis(data, context(data)).analyse().available


def test_conflicting_history_remains_visible_through_both_entry_points() -> None:
    data = log()
    supplied = LogAnalysisContext(parameters={}, configuration_steps={}, parameter_history=ParameterHistory({"Q_ENABLE": 2.0}))
    result = PlaneRCFailsafeAnalysis(data, supplied).analyse()
    assert any("provenance" in r.message for r in result.outcomes)
    assert not any(r.group == "Logged configuration" for r in result.outcomes)


def test_unreadable_timing_keeps_untimed_messages_and_warning() -> None:
    data = log()
    data.schemas["MSG"].multipliers[0] = None
    result = PlaneRCFailsafeAnalysis(data, context(data)).analyse()
    assert any(r.source == "MSG" and r.timestamp_us is None for r in result.outcomes)
    assert "incomplete" in result.reason


def test_input_recovery_does_not_end_the_paired_stage_group() -> None:
    data = log(messages=((1.2, "RC Short Failsafe On"), (3, "RC Short Failsafe Cleared")))
    rows = PlaneRCFailsafeAnalysis(data, context(data)).analyse().outcomes
    clear = next(r for r in rows if r.message == "Short RC failsafe cleared.")
    assert clear.group == "Event 1"
    assert clear.timestamp_us == 3e6


def test_coincident_cross_source_observations_have_a_limit_note() -> None:
    data = log(modes=((1.2, 1, 3),))
    rows = PlaneRCFailsafeAnalysis(data, context(data)).analyse().outcomes
    assert any("Coincident" in r.message for r in rows)


def test_unchanged_settings_are_concise_with_names_and_numeric_evidence() -> None:
    data = log(messages=((1.2, "RC Short Failsafe On"), (1.4, "RC Long Failsafe On: switched to RTL")))
    result = PlaneRCFailsafeAnalysis(data, context(data)).analyse()
    settings = [r for r in result.outcomes if r.group == "Logged configuration"]
    assert not settings
    assert any(
        "Configured action: RTL" in r.message and r.evidence is not None and r.evidence.get("FS_LONG_ACTN") == 1.0
        for r in result.outcomes
    )
    assert not any("[1]" in r.message or "(1)" in r.message for r in settings)
    assert any("Failsafe to recovery:" in r.message for r in result.outcomes)


def test_distinct_changes_and_unknown_setting_values_remain_identifiable() -> None:
    data = log(messages=((1.2, "RC Short Failsafe On"), (1.8, "RC Short Failsafe On")))
    data.parameter_history = ParameterHistory(
        {"FS_SHORT_ACTN": 1.0, "Q_ENABLE": 0.0}, {"FS_SHORT_ACTN": (ParameterChange(1.5, 99.0),)}
    )
    settings = PlaneRCFailsafeAnalysis(data, context(data)).analyse().outcomes
    assert any("CIRCLE" in r.message for r in settings)
    assert any("99.0" in r.message for r in settings)


def test_qualified_timeline_precedes_untimed_and_limits_when_other_source_clock_is_bad() -> None:
    data = log(messages=((4, "RC Short Failsafe On"), (2, "RC Short Failsafe Cleared")))
    result = PlaneRCFailsafeAnalysis(data, context(data)).analyse()
    timed = [r.timestamp_us for r in result.outcomes if r.timestamp_us is not None]
    assert timed == sorted(timed)
    untimed = [r for r in result.outcomes if r.group == "Untimed observations"]
    assert [r.evidence for r in untimed] == [{"recorded_time_s": 4.0}, {"recorded_time_s": 2.0}]
    assert result.outcomes[-1].group == "Evidence limits"


def test_best_guess_is_not_confused_with_observed_circle() -> None:
    data = log()
    data.parameter_history = ParameterHistory({"FS_SHORT_ACTN": 0.0, "Q_ENABLE": 0.0})
    rows = PlaneRCFailsafeAnalysis(data, context(data)).analyse().outcomes
    stage = next(r for r in rows if "Short failsafe — Configured action:" in r.message)
    assert "Configured action: Best guess; Observed response: CIRCLE" in stage.message
    assert stage.evidence is not None
    assert stage.evidence["FS_SHORT_ACTN"] == 0
    assert stage.evidence["observed_mode"] == 1
    assert stage.evidence["observed_response_time_s"] == 1.1
    assert not any(r.message == "Short RC failsafe recorded." for r in rows)


def test_boundary_ambiguity_never_becomes_stage_response_in_presentation() -> None:
    data = log(modes=((1.1, 1, 3), (1.2, 11, 3)))
    rows = PlaneRCFailsafeAnalysis(data, context(data)).analyse().outcomes
    stage = next(r for r in rows if "Short failsafe — Configured action:" in r.message)
    assert "Observed response: No matching mode transition recorded" in stage.message
    assert stage.evidence is not None
    assert "observed_mode" not in stage.evidence
    assert any("CIRCLE entered" in r.message for r in rows)
    assert any("RTL entered" in r.message for r in rows)


def test_recovery_display_rounds_only_presentation_not_evidence() -> None:
    data = log((1, 2, 0, 1))
    columns = data.get_message_columns("RCI2")
    assert columns is not None
    columns["TimeUS"][-1] = 3.234567
    rows = PlaneRCFailsafeAnalysis(data, context(data)).analyse().outcomes
    elapsed = next(r for r in rows if r.message.startswith("Failsafe to recovery:"))
    assert "2.2 s" in elapsed.message
    assert "intervening states are uncertain" in elapsed.message
    assert elapsed.evidence == {"assertion_to_valid_input_elapsed_s": 3.234567 - 1}


def test_change_to_other_action_is_not_hidden_by_stage_summary() -> None:
    data = log(messages=((1.2, "RC Short Failsafe On"), (1.8, "RC Short Failsafe On")))
    data.parameter_history = ParameterHistory(
        {"FS_SHORT_ACTN": 1.0, "FS_LONG_ACTN": 1.0, "Q_ENABLE": 0.0},
        {"FS_LONG_ACTN": (ParameterChange(1.5, 4.0),)},
    )
    rows = PlaneRCFailsafeAnalysis(data, context(data)).analyse().outcomes
    changed = next(r for r in rows if r.message == "Long failsafe action: AUTO")
    assert changed.timestamp_us == 1.8e6
    assert changed.evidence == {"FS_LONG_ACTN": 4.0}


def test_setting_change_between_response_and_message_keeps_uncertainty() -> None:
    data = log()
    data.parameter_history = ParameterHistory(
        {"FS_SHORT_ACTN": 0.0, "Q_ENABLE": 0.0}, {"FS_SHORT_ACTN": (ParameterChange(1.15, 1.0),)}
    )
    rows = PlaneRCFailsafeAnalysis(data, context(data)).analyse().outcomes
    stage = next(r for r in rows if "Short failsafe — Configured action:" in r.message)
    assert "historical applicability uncertain" in stage.message
    assert "Observed response: CIRCLE" in stage.message
    assert stage.evidence is not None
    assert stage.evidence["FS_SHORT_ACTN"] == 1.0
    assert stage.source == "MSG"


def test_initial_unanchored_state_is_neutral_with_raw_flags_retained() -> None:
    data = log((2, 1), (), ())
    rows = PlaneRCFailsafeAnalysis(data, context(data)).analyse().outcomes
    initial = next(r for r in rows if r.source == "RCI2")
    assert initial.message == "RC input state observed."
    assert initial.evidence is not None
    assert initial.evidence["Flags"] == 2.0
    assert initial.severity == "informational"
    assert not any(r.message == "QuadPlane: Disabled" for r in rows)
    assert rows[-1].message == "Observed events do not certify a successful deliberate test or safe airborne RTL."


def test_enabled_quadplane_scope_is_one_near_top_warning_not_fault() -> None:
    data = log(messages=((1.2, "RC Short Failsafe On"), (1.8, "RC Short Failsafe On")))
    data.parameter_history = ParameterHistory(
        {"Q_ENABLE": 1.0, "FS_SHORT_ACTN": 0.0}, {"Q_ENABLE": (ParameterChange(1.5, 2.0),)}
    )
    rows = PlaneRCFailsafeAnalysis(data, context(data)).analyse().outcomes
    scope = [r for r in rows if r.message == "QuadPlane-specific failsafe behaviour is not assessed."]
    assert len(scope) == 1
    assert rows[0] == scope[0]
    assert scope[0].severity == "warning"
    assert scope[0].evidence == {"recorded_Q_ENABLE_1": 1.0, "recorded_Q_ENABLE_2": 2.0}
    assert not any(r.severity == "critical" for r in rows)
    assert any("QuadPlane: VTOL AUTO enabled" in r.message for r in rows)


def test_historical_enabled_then_disabled_still_has_scope_warning() -> None:
    data = log(messages=((1.2, "RC Short Failsafe On"), (1.8, "RC Short Failsafe On")))
    data.parameter_history = ParameterHistory(
        {"Q_ENABLE": 2.0, "FS_SHORT_ACTN": 0.0}, {"Q_ENABLE": (ParameterChange(1.5, 0.0),)}
    )
    rows = PlaneRCFailsafeAnalysis(data, context(data)).analyse().outcomes
    assert rows[0].message == "QuadPlane-specific failsafe behaviour is not assessed."
    assert any(r.message == "QuadPlane: Disabled" for r in rows)


def test_quadplane_scope_does_not_hide_material_timing_warning() -> None:
    data = log()
    data.parameter_history = ParameterHistory({"Q_ENABLE": 2.0})
    data.schemas["MSG"].multipliers[0] = None
    rows = PlaneRCFailsafeAnalysis(data, context(data)).analyse().outcomes
    assert rows[0].message == "QuadPlane-specific failsafe behaviour is not assessed."
    assert any(r.group == "Evidence limits" and r.severity == "warning" for r in rows)
