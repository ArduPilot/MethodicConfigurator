#!/usr/bin/env python3

"""
Behavior-driven tests for the MODE flight mode change analysis.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2026 Arcco Chakraborty <f20250719@pilani.bits-pilani.ac.in>

SPDX-License-Identifier: GPL-3.0-or-later
"""

import numpy as np
import pytest

from ardupilot_methodic_configurator.log_analysis.data_model_availability_mode import (
    MODE_REASONS,
    ModeLogAnalysis,
    ModeReasonKind,
)
from ardupilot_methodic_configurator.log_analysis.data_model_log_analysis import LOG_ANALYSIS_SUBSYSTEMS, analyze_log
from ardupilot_methodic_configurator.log_analysis.data_model_log_analysis_context import LogAnalysisContext
from ardupilot_methodic_configurator.log_analysis.data_model_log_data import LogData

# ModeReason values from libraries/AP_Vehicle/ModeReason.h at ArduPilot Copter-4.7.3 (d9c5097c)
UNKNOWN = 0
RC_COMMAND = 1
GCS_COMMAND = 2
RADIO_FAILSAFE = 3
BATTERY_FAILSAFE = 4
MISSION_END = 8
AUX_FUNCTION = 53

# Copter flight mode numbers
STABILIZE = 0
ALT_HOLD = 2
AUTO = 3
LOITER = 5
RTL = 6
LAND = 9

COPTER_MODES_DOC = {
    "FLTMODE1": {"values": {"0": "Stabilize", "2": "AltHold", "3": "Auto", "5": "Loiter", "6": "RTL", "9": "Land"}}
}

# Each MODE row is (time in seconds, ModeNum, Rsn); each ARM row is (time in seconds, ArmState)
ModeRow = tuple[float, float, float]
ArmRow = tuple[float, float]


def _context(apm_doc: dict | None = None, configuration_steps: dict | None = None) -> LogAnalysisContext:
    return LogAnalysisContext(parameters={}, configuration_steps=configuration_steps or {}, apm_doc=apm_doc)


def _array(**fields: list[float]) -> np.ndarray:
    """Build a structured array with one float column per keyword."""
    return np.array(list(zip(*fields.values(), strict=True)), dtype=[(name, "f8") for name in fields])


def _log(modes: tuple[ModeRow, ...], arms: tuple[ArmRow, ...] | None = ()) -> LogData:
    """Build a log from MODE rows and ARM rows; arms=None leaves the ARM message out entirely."""
    log = LogData()
    if modes:
        log.add_message_columns(
            "MODE",
            _array(
                TimeUS=[row[0] for row in modes],
                Mode=[row[1] for row in modes],
                ModeNum=[row[1] for row in modes],
                Rsn=[row[2] for row in modes],
            ),
        )
    if arms:
        log.add_message_columns("ARM", _array(TimeUS=[row[0] for row in arms], ArmState=[row[1] for row in arms]))
    return log


def _analyse(modes: tuple[ModeRow, ...], arms: tuple[ArmRow, ...] | None = ((1.0, 1),), apm_doc: dict | None = None):  # noqa: ANN202
    return ModeLogAnalysis(_log(modes, arms), _context(COPTER_MODES_DOC if apm_doc is None else apm_doc)).analyse()


# Availability and readability


def test_user_is_told_the_analysis_cannot_run_without_mode_records() -> None:
    """
    Explain that there is nothing to analyse without MODE records.

    GIVEN a log without MODE records,
    WHEN the flight mode analysis runs,
    THEN it is unavailable and says why.
    """
    result = ModeLogAnalysis(_log(()), _context()).analyse()

    assert not result.available
    assert result.reason == "No MODE data available for analysis"
    assert result.name == "Flight Mode Analysis"


@pytest.mark.parametrize("missing", ["TimeUS", "ModeNum", "Rsn"])
def test_user_is_told_which_mode_fields_are_missing(missing: str) -> None:
    """
    Name the MODE field the analysis needs but the log lacks.

    GIVEN MODE records without one of TimeUS, ModeNum or Rsn,
    WHEN the flight mode analysis runs,
    THEN it is unavailable and names the missing field.
    """
    fields = {"TimeUS": [10.0], "ModeNum": [5.0], "Rsn": [1.0]}
    del fields[missing]
    log = LogData()
    log.add_message_columns("MODE", _array(**fields))

    result = ModeLogAnalysis(log, _context()).analyse()

    assert not result.available
    assert result.reason == f"MODE records lack the {missing} field"


def test_records_with_non_finite_values_are_skipped_and_counted() -> None:
    """
    Skip MODE records that cannot be read, and say how many.

    GIVEN a failsafe change to RTL and one MODE record whose ModeNum is NaN,
    WHEN the flight mode analysis runs,
    THEN the failsafe is still reported and the summary counts the skipped record.
    """
    result = _analyse(((5.0, LOITER, RC_COMMAND), (20.0, float("nan"), RC_COMMAND), (30.0, RTL, RADIO_FAILSAFE)))

    assert [outcome.message for outcome in result.outcomes] == ["Switched from Loiter to RTL: radio failsafe"]
    assert result.reason.endswith("; 1 MODE record(s) with non-finite values skipped")


def test_user_is_told_when_no_mode_record_can_be_read() -> None:
    """
    Report an unavailable analysis when every MODE record is unreadable.

    GIVEN MODE records whose times are all NaN,
    WHEN the flight mode analysis runs,
    THEN it is unavailable and says the records could not be read.
    """
    result = _analyse(((float("nan"), LOITER, RC_COMMAND),))

    assert not result.available
    assert result.reason == "No MODE record has finite TimeUS, ModeNum and Rsn values"


# Which changes become findings


def test_pilot_and_ground_station_changes_are_counted_but_not_reported() -> None:
    """
    Count changes a person commanded without listing them as findings.

    GIVEN an armed flight changed by the radio, the ground station and an auxiliary switch,
    WHEN the flight mode analysis runs,
    THEN there are no findings and the summary counts three commanded changes.
    """
    modes = ((2.0, STABILIZE, RC_COMMAND), (10.0, LOITER, RC_COMMAND), (20.0, AUTO, GCS_COMMAND), (30.0, LAND, AUX_FUNCTION))

    result = _analyse(modes)

    assert result.available
    assert not result.outcomes
    assert result.reason == "3 flight mode change(s) while armed: 3 commanded by the pilot or a ground station, 0 automatic"


def test_user_sees_what_the_vehicle_did_in_response_to_a_failsafe() -> None:
    """
    Report a failsafe mode change as a warning that names both modes and the reason.

    GIVEN an armed flight in Loiter that a radio failsafe switched to RTL at 523.4 s,
    WHEN the flight mode analysis runs,
    THEN one warning reports the switch, its time, the new mode number and the logged values.
    """
    result = _analyse(((2.0, LOITER, RC_COMMAND), (523.4, RTL, RADIO_FAILSAFE)))

    (outcome,) = result.outcomes
    assert outcome.message == "Switched from Loiter to RTL: radio failsafe"
    assert outcome.severity == "warning"
    assert outcome.timestamp_us == pytest.approx(523.4e6)
    assert outcome.value == RTL
    assert outcome.source == "MODE"
    assert outcome.evidence == {"ModeNum": float(RTL), "Rsn": float(RADIO_FAILSAFE)}
    assert result.reason == "1 flight mode change(s) while armed: 0 commanded by the pilot or a ground station, 1 automatic"


def test_automatic_changes_that_are_not_failsafes_are_informational() -> None:
    """
    Report automatic changes that are part of normal operation as informational.

    GIVEN an Auto mission that ends and switches the vehicle to Land,
    WHEN the flight mode analysis runs,
    THEN the change is reported as informational.
    """
    (outcome,) = _analyse(((2.0, AUTO, GCS_COMMAND), (300.0, LAND, MISSION_END))).outcomes

    assert outcome.message == "Switched from Auto to Land: mission complete"
    assert outcome.severity == "informational"


def test_a_change_with_no_recorded_reason_is_reported() -> None:
    """
    Report a change logged with reason 0 rather than dropping it.

    GIVEN Copter's flip mode returning to Stabilize, which ArduPilot logs with ModeReason UNKNOWN (0),
    WHEN the flight mode analysis runs,
    THEN the change is reported as informational with "no reason recorded".
    """
    flip = 14
    (outcome,) = _analyse(((2.0, flip, RC_COMMAND), (4.0, STABILIZE, UNKNOWN))).outcomes

    assert outcome.message == "Switched from mode 14 to Stabilize: no reason recorded"
    assert outcome.severity == "informational"


def test_a_reason_newer_than_this_table_is_reported_by_number() -> None:
    """
    Report a reason added by newer firmware by its number.

    GIVEN a change logged with a ModeReason value that this analysis does not know,
    WHEN the flight mode analysis runs,
    THEN the change is reported as informational with the raw reason number.
    """
    (outcome,) = _analyse(((2.0, LOITER, RC_COMMAND), (9.0, RTL, 99))).outcomes

    assert outcome.message == "Switched from Loiter to RTL: reason 99"
    assert outcome.severity == "informational"


def test_several_automatic_changes_are_reported_in_time_order() -> None:
    """
    Report every automatic change, sorted by time even when the records are not.

    GIVEN a battery failsafe to RTL and a later failsafe to Land, logged out of time order,
    WHEN the flight mode analysis runs,
    THEN both are reported, earliest first, each naming the mode it left.
    """
    modes = ((40.0, LAND, BATTERY_FAILSAFE), (2.0, LOITER, RC_COMMAND), (20.0, RTL, BATTERY_FAILSAFE))

    result = _analyse(modes)

    assert [outcome.message for outcome in result.outcomes] == [
        "Switched from Loiter to RTL: battery failsafe",
        "Switched from RTL to Land: battery failsafe",
    ]


# Records that are not mode changes


def test_a_mode_logged_again_at_log_start_is_not_a_change() -> None:
    """
    Ignore the identical MODE record that ArduPilot writes again when a log starts.

    GIVEN two identical Stabilize records 0.2 s apart (as in the repository's 80k test log),
    WHEN the flight mode analysis runs,
    THEN no change is counted.
    """
    result = _analyse(((140.2, STABILIZE, RC_COMMAND), (140.4, STABILIZE, RC_COMMAND)))

    assert not result.outcomes
    assert result.reason == "No flight mode changes while armed"


def test_a_mode_logged_again_at_arming_with_a_new_reason_is_not_a_change() -> None:
    """
    Ignore Copter's arming record of the current mode, even when its reason differs.

    GIVEN Loiter selected by the radio, then selected again by the ground station (which Copter does not log),
    WHEN the vehicle arms and Copter logs Loiter again with the ground-station reason,
    THEN no change is counted, because the mode itself did not change.
    """
    result = _analyse(((2.0, LOITER, RC_COMMAND), (10.0, LOITER, GCS_COMMAND)), arms=((10.0, 1),))

    assert not result.outcomes
    assert result.reason == "No flight mode changes while armed"


# Armed time


def test_changes_made_while_disarmed_are_ignored() -> None:
    """
    Analyse only the changes made while armed.

    GIVEN a log recorded while disarmed, with a failsafe change before arming and after disarming,
    WHEN the flight mode analysis runs,
    THEN only the armed changes are counted.
    """
    modes = (
        (1.0, STABILIZE, RC_COMMAND),
        (5.0, RTL, RADIO_FAILSAFE),
        (15.0, LOITER, RC_COMMAND),
        (40.0, LAND, BATTERY_FAILSAFE),
    )
    arms = ((10.0, 1), (30.0, 0))

    result = _analyse(modes, arms=arms)

    assert not result.outcomes
    assert result.reason == "1 flight mode change(s) while armed: 1 commanded by the pilot or a ground station, 0 automatic"


def test_a_log_that_starts_armed_counts_the_changes_before_its_first_disarm() -> None:
    """
    Treat the time before a log's first ARM record as armed when that record is a disarm.

    GIVEN a log that starts armed in AltHold (LOG_DISARMED=0, as in the repository's Tarot X4 log),
    WHEN the pilot selects Loiter and the only ARM record is the disarm at the end,
    THEN the change to Loiter is counted as an armed change.
    """
    result = _analyse(((709.4, ALT_HOLD, RC_COMMAND), (732.9, LOITER, RC_COMMAND)), arms=((836.3, 0),))

    assert result.reason == "1 flight mode change(s) while armed: 1 commanded by the pilot or a ground station, 0 automatic"


def test_a_log_that_ends_armed_counts_the_changes_after_the_last_arm() -> None:
    """
    Treat the time after the last arming as armed when the log ends without a disarm.

    GIVEN a flight that arms and then ends abruptly (for example a power loss) after a failsafe to Land,
    WHEN the flight mode analysis runs,
    THEN the failsafe is reported.
    """
    result = _analyse(((2.0, LOITER, RC_COMMAND), (50.0, LAND, BATTERY_FAILSAFE)), arms=((3.0, 1),))

    assert [outcome.message for outcome in result.outcomes] == ["Switched from Loiter to Land: battery failsafe"]


def test_a_change_logged_at_the_arming_time_counts_as_armed() -> None:
    """
    Count a change at exactly the arming time as armed.

    GIVEN a failsafe change logged at the same time as the ARM record,
    WHEN the flight mode analysis runs,
    THEN the change is reported.
    """
    result = _analyse(((2.0, LOITER, RC_COMMAND), (10.0, RTL, RADIO_FAILSAFE)), arms=((10.0, 1),))

    assert len(result.outcomes) == 1


def test_without_arm_records_every_change_is_used_and_the_user_is_told() -> None:
    """
    Use every change when the armed time is unknown, and say so.

    GIVEN a log without ARM records and a failsafe change to RTL,
    WHEN the flight mode analysis runs,
    THEN the failsafe is reported and the summary says the armed time is unknown.
    """
    result = _analyse(((2.0, LOITER, RC_COMMAND), (20.0, RTL, RADIO_FAILSAFE)), arms=None)

    assert [outcome.message for outcome in result.outcomes] == ["Switched from Loiter to RTL: radio failsafe"]
    assert result.reason == (
        "1 flight mode change(s) in the log: 0 commanded by the pilot or a ground station, 1 automatic; "
        "no ARM message, so the armed time is unknown and every change was used"
    )


def test_unreadable_arm_records_are_treated_as_missing() -> None:
    """
    Treat ARM records that cannot be read like a log without ARM records.

    GIVEN ARM records whose times are all NaN and a failsafe change to RTL,
    WHEN the flight mode analysis runs,
    THEN the failsafe is reported and the summary says the armed time is unknown.
    """
    result = _analyse(((2.0, LOITER, RC_COMMAND), (20.0, RTL, RADIO_FAILSAFE)), arms=((float("nan"), 1),))

    assert len(result.outcomes) == 1
    assert result.reason.endswith("no ARM message, so the armed time is unknown and every change was used")


def test_without_arm_records_a_log_without_changes_says_so_plainly() -> None:
    """
    Say plainly that nothing changed, without a note on the unknown armed time.

    GIVEN a log without ARM records whose only MODE records are the same mode written twice (as in the 80k test log),
    WHEN the flight mode analysis runs,
    THEN the summary says there were no mode changes in the log.
    """
    result = _analyse(((140.2, STABILIZE, RC_COMMAND), (140.4, STABILIZE, RC_COMMAND)), arms=None)

    assert result.available
    assert not result.outcomes
    assert result.reason == "No flight mode changes in the log"


# Mode names


def test_rover_mode_names_come_from_its_mode_parameters() -> None:
    """
    Name Rover modes, which are documented on MODE1 rather than FLTMODE1.

    GIVEN Rover documentation that names modes 0 (Manual) and 11 (RTL),
    WHEN a failsafe switches the rover from Manual to RTL,
    THEN both modes are named.
    """
    rover_doc = {"MODE1": {"values": {"0": "Manual", "11": "RTL"}}}

    (outcome,) = _analyse(((2.0, 0, RC_COMMAND), (9.0, 11, RADIO_FAILSAFE)), apm_doc=rover_doc).outcomes

    assert outcome.message == "Switched from Manual to RTL: radio failsafe"


def test_mode_numbers_are_shown_without_mode_documentation() -> None:
    """
    Fall back to mode numbers when the mode names are unknown.

    GIVEN no parameter documentation,
    WHEN a failsafe switches the vehicle from mode 5 to mode 6,
    THEN the modes are reported by number.
    """
    (outcome,) = _analyse(((2.0, LOITER, RC_COMMAND), (9.0, RTL, RADIO_FAILSAFE)), apm_doc={}).outcomes

    assert outcome.message == "Switched from mode 5 to mode 6: radio failsafe"


# Configuration step and registry


def test_findings_link_the_step_that_documents_mode_records() -> None:
    """
    Link findings to the configuration step that documents MODE records.

    GIVEN configuration steps whose flight-modes step lists MODE among its related log messages,
    WHEN a failsafe change is reported,
    THEN the finding and the result link that step.
    """
    steps = {"22_flight_modes.param": {"related_bin_messages": {"MODE": {"name": "Flight modes", "required": True}}}}
    log = _log(((2.0, LOITER, RC_COMMAND), (9.0, RTL, RADIO_FAILSAFE)), arms=((1.0, 1),))

    result = ModeLogAnalysis(log, _context(COPTER_MODES_DOC, steps)).analyse()

    assert result.related_step == "22_flight_modes.param"
    assert result.outcomes[0].related_step == "22_flight_modes.param"


def test_flight_mode_analysis_is_registered_with_the_mode_availability_check() -> None:
    """
    Register the analysis under the existing "mode" subsystem.

    GIVEN the log-analysis registry,
    WHEN a log with a failsafe mode change is analysed,
    THEN the "mode" subsystem pairs its availability check with this analysis.
    """
    (spec,) = [spec for spec in LOG_ANALYSIS_SUBSYSTEMS if spec.key == "mode"]
    assert spec.analysis_model is ModeLogAnalysis

    log = _log(((2.0, LOITER, RC_COMMAND), (9.0, RTL, RADIO_FAILSAFE)), arms=((1.0, 1),))
    summary = analyze_log(log, _context(COPTER_MODES_DOC))

    (analysis,) = [result for result in summary.analysis_results if result.subsystem_key == "mode"]
    assert analysis.name == "Flight Mode Analysis"
    assert len(analysis.outcomes) == 1


# The reason table


def test_every_mode_reason_up_to_copter_4_7_is_described() -> None:
    """
    Describe every ModeReason value that ArduPilot defined at Copter-4.7.3.

    GIVEN ModeReason values 0 to 55,
    WHEN the reason table is consulted,
    THEN each value has a non-empty description.
    """
    assert sorted(MODE_REASONS) == list(range(56))
    assert all(reason.description for reason in MODE_REASONS.values())


def test_only_failsafe_and_protective_responses_are_warnings() -> None:
    """
    Classify the reasons whose mode change is a failsafe or protective response as warnings.

    GIVEN the reason table,
    WHEN the failsafe and commanded reasons are listed,
    THEN they match the reasons traced to ArduPilot's failsafe paths and to direct pilot or ground-station commands.
    """
    failsafes = {number for number, reason in MODE_REASONS.items() if reason.kind is ModeReasonKind.FAILSAFE}
    commanded = {number for number, reason in MODE_REASONS.items() if reason.kind is ModeReasonKind.COMMANDED}

    assert failsafes == {3, 4, 5, 6, 7, 10, 11, 14, 17, 19, 23, 24, 25, 28, 29, 50, 51}
    assert commanded == {1, 2, 42, 52, 53}
