#!/usr/bin/env python3

"""
Behavior-driven tests for the RFND rangefinder availability and analysis models.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2026 Sne-k

SPDX-License-Identifier: GPL-3.0-or-later
"""

import json
from pathlib import Path

import numpy as np
import pytest

from ardupilot_methodic_configurator.log_analysis.data_model_availability_rangefinder import (
    RangefinderLogAnalysis,
    RangefinderLogAvailabilityModel,
)
from ardupilot_methodic_configurator.log_analysis.data_model_log_analysis import LOG_ANALYSIS_SUBSYSTEMS, analyze_log
from ardupilot_methodic_configurator.log_analysis.data_model_log_analysis_context import LogAnalysisContext
from ardupilot_methodic_configurator.log_analysis.data_model_log_analysis_result import LogAnalysis
from ardupilot_methodic_configurator.log_analysis.data_model_log_data import LogData, MessageSchema

# RangeFinder::Status
NOT_CONNECTED, NO_DATA, OUT_OF_RANGE_LOW, OUT_OF_RANGE_HIGH, GOOD, POWERED_DOWN = 0, 1, 2, 3, 4, 5
DOWN, FORWARD = 25, 0
# POWR.Safety: bit 1 is the safety switch being armed, bit 2 the vehicle being armed
SAFETY_DISARMED, SAFETY_ARMED = 2.0, 6.0

RANGEFINDER_STEP = "62_range_finder.param"
STEPS: dict = {RANGEFINDER_STEP: {"forced_parameters": {"RNGFND1_TYPE": {}}}}

# LOG_BITMASK bit documentation of each vehicle, as in apm.pdef.xml
COPTER_BITMASK = "0:Fast Attitude,3:System Performance,4:Control Tuning,9:Battery Monitor"
PLANE_BITMASK = "0:Fast Attitude,4:Control Tuning,9:Battery Monitor,14:Rangefinder"
ROVER_BITMASK = "0:Fast Attitude,4:Throttle,9:Battery Monitor,10:Rangefinder"

ARMED_FROM_ONE_SECOND = ((1.0, 1.0),)


def _context(parameters: dict[str, float] | None = None, apm_doc: dict | None = None) -> LogAnalysisContext:
    return LogAnalysisContext(parameters=parameters or {}, configuration_steps=STEPS, apm_doc=apm_doc)


def _array(**fields: list[float]) -> np.ndarray:
    """Build a structured array with one float column per keyword."""
    return np.array(list(zip(*fields.values(), strict=True)), dtype=[(name, "f8") for name in fields])


def _log(
    statuses: list[int] | None,
    *,
    distances: list[float] | None = None,
    instance: int = 0,
    arm: tuple[tuple[float, float], ...] | None = ARMED_FROM_ONE_SECOND,
    omit: tuple[str, ...] = (),
    **fields: list[float],
) -> LogData:
    """
    Build a 4.7 Copter log with RFND rows of one rangefinder, one row every 0.1 s from 0 s, and ARM rows (time, ArmState).

    Dist defaults to 1 m, Orient to facing down and Quality to -1 (not reported).
    The default ARM row arms the vehicle at 1 s, so the first ten readings are on the ground, disarmed.
    """
    log = LogData(vehicle_type="ArduCopter")
    if statuses is not None:
        n = len(statuses)
        columns = {
            "TimeUS": [round(0.1 * i, 1) for i in range(n)],
            "Instance": [float(instance)] * n,
            "Dist": distances if distances is not None else [1.0] * n,
            "Stat": [float(status) for status in statuses],
            "Orient": [float(DOWN)] * n,
            "Quality": [-1.0] * n,
        }
        columns.update(fields)
        log.add_message_columns("RFND", _array(**{name: values for name, values in columns.items() if name not in omit}))
    if arm:
        log.add_message_columns(
            "ARM", _array(TimeUS=[time_s for time_s, _state in arm], ArmState=[state for _time_s, state in arm])
        )
    return log


def _with_safety(log: LogData, *rows: tuple[float, float]) -> LogData:
    """Add POWR rows (time, Safety) to a log."""
    log.add_message_columns("POWR", _array(TimeUS=[time_s for time_s, _bits in rows], Safety=[bits for _time_s, bits in rows]))
    return log


def _rfnd_rows(log: LogData) -> np.ndarray:
    rows = log.get_message_columns("RFND")
    assert rows is not None
    return rows


def _analyse(log: LogData, parameters: dict[str, float] | None = None) -> list[LogAnalysis]:
    return RangefinderLogAnalysis(log, _context(parameters)).analyse().outcomes


def _warnings(outcomes: list[LogAnalysis]) -> list[LogAnalysis]:
    return [outcome for outcome in outcomes if outcome.severity == "warning"]


# ---------------------------------------------------------------------------
# Availability
# ---------------------------------------------------------------------------


def test_user_sees_rangefinder_data_is_ready_for_analysis() -> None:
    """
    Report readable RFND data as available and link it to the range finder step.

    GIVEN a log with complete RFND records,
    WHEN the rangefinder availability check runs,
    THEN the data is available without issues and linked to the step that sets RNGFND1_TYPE,
    because no configuration step documents RFND.
    """
    result = RangefinderLogAvailabilityModel(_log([GOOD] * 3), _context({"RNGFND1_TYPE": 20.0})).check()

    assert result.available
    assert not result.issues
    assert result.name == "Rangefinder"
    assert result.related_step == RANGEFINDER_STEP


def test_rangefinder_check_does_not_apply_without_a_configured_rangefinder() -> None:
    """
    Treat a vehicle without a rangefinder as not applicable rather than as missing data.

    GIVEN a log without RFND records and every RNGFNDn_TYPE at 0,
    WHEN the rangefinder availability check runs,
    THEN the data is unavailable for information only, without issues to fix.
    """
    result = RangefinderLogAvailabilityModel(_log(None), _context({"RNGFND1_TYPE": 0.0, "RNGFND2_TYPE": 0.0})).check()

    assert not result.available
    assert result.state == "info"
    assert not result.issues
    assert "No rangefinder is configured" in result.reason


@pytest.mark.parametrize(
    ("vehicle_type", "bitmask", "bit"),
    [
        ("ArduCopter", COPTER_BITMASK, 4),
        ("Heli", COPTER_BITMASK, 4),
        ("ArduPlane", PLANE_BITMASK, 14),
        ("ArduRover", ROVER_BITMASK, 10),
        ("Rover", ROVER_BITMASK, 10),
    ],
)
def test_user_is_told_which_log_bitmask_bit_logs_rfnd_on_their_vehicle(vehicle_type: str, bitmask: str, bit: int) -> None:
    """
    Offer the vehicle's own LOG_BITMASK bit when a configured rangefinder has no RFND rows.

    GIVEN a log of a vehicle with a configured rangefinder, no RFND records and LOG_BITMASK at 1,
    WHEN the rangefinder availability check runs,
    THEN the issue suggests setting the bit that vehicle logs RFND with: Control Tuning on Copter and Heli,
    Rangefinder on Plane and Rover, whose logs name it ArduRover.
    """
    apm_doc = {"LOG_BITMASK": {"fields": {"Bitmask": bitmask}}}
    log = _log(None)
    log.vehicle_type = vehicle_type

    result = RangefinderLogAvailabilityModel(log, _context({"RNGFND1_TYPE": 20.0, "LOG_BITMASK": 1.0}, apm_doc)).check()

    assert not result.available
    assert result.state == "warning"
    assert result.reason == "Rangefinder logging is disabled in LOG_BITMASK"
    (issue,) = result.issues
    assert issue.param_name == "LOG_BITMASK"
    assert issue.suggested_value == 1.0 + (1 << bit)
    assert issue.config_step == RANGEFINDER_STEP


def test_user_learns_an_undetected_rangefinder_is_not_logged() -> None:
    """
    Explain that ArduPilot logs RFND only for rangefinders it detected.

    GIVEN a log with the second rangefinder configured, its LOG_BITMASK bit set and no RFND records,
    WHEN the rangefinder availability check runs,
    THEN the reason points at the rangefinder's wiring and settings rather than at logging.
    """
    apm_doc = {"LOG_BITMASK": {"fields": {"Bitmask": COPTER_BITMASK}}}

    result = RangefinderLogAvailabilityModel(_log(None), _context({"RNGFND2_TYPE": 8.0, "LOG_BITMASK": 16.0}, apm_doc)).check()

    assert not result.available
    assert "only for rangefinders it detected" in result.reason
    assert [issue.message for issue in result.issues] == ["No RFND messages found"]


def test_user_learns_which_of_several_rangefinders_was_not_detected() -> None:
    """
    Report a configured rangefinder without RFND records although another rangefinder has them.

    GIVEN two configured rangefinders of which only the first has RFND records,
    WHEN the full log analysis runs,
    THEN one issue names rangefinder 2 without suggesting LOG_BITMASK, and rangefinder 1 is still analysed.
    """
    summary = analyze_log(_log([GOOD] * 20), _context({"RNGFND1_TYPE": 20.0, "RNGFND2_TYPE": 8.0}))

    availability, analysis = next(
        pair for pair in summary.paired_availability_and_analysis_results() if pair[0].subsystem_key == "rangefinder"
    )
    assert availability.available
    assert availability.state == "warning"
    (issue,) = availability.issues
    assert issue.message == "Rangefinder 2 is configured but was not detected, check its wiring and settings"
    assert issue.param_name is None
    assert issue.config_step == RANGEFINDER_STEP
    assert analysis is not None
    assert [outcome.instance for outcome in analysis.outcomes] == [0]


def test_user_sees_which_rfnd_field_is_missing() -> None:
    """
    Name a field the log's RFND schema lacks.

    GIVEN RFND records without the Stat field,
    WHEN the rangefinder availability check runs,
    THEN the data has an availability issue naming Stat.
    """
    result = RangefinderLogAvailabilityModel(_log([GOOD] * 3, omit=("Stat",)), _context()).check()

    assert result.state == "warning"
    assert [issue.message for issue in result.issues] == ["Stat field not present in this firmware's RFND schema"]


# ---------------------------------------------------------------------------
# Status while armed
# ---------------------------------------------------------------------------


def test_user_sees_a_healthy_rangefinder_without_warnings() -> None:
    """
    Summarise a rangefinder that read Good throughout the flight.

    GIVEN a rangefinder that reported Good in every reading,
    WHEN the rangefinder analysis runs,
    THEN the user sees its armed readings were all Good and gets no warning.
    """
    outcomes = _analyse(_log([GOOD] * 30))

    assert not _warnings(outcomes)
    assert "Rangefinder 1 time in each status while armed: Good 2.0 s (100.0 %)" in [o.message for o in outcomes]


@pytest.mark.parametrize(("status", "status_name"), [(NO_DATA, "NoData"), (NOT_CONNECTED, "NotConnected")])
def test_user_is_warned_when_the_rangefinder_fails_while_armed(status: int, status_name: str) -> None:
    """
    Warn about each status that would have stopped the vehicle from arming.

    GIVEN a rangefinder that failed in two separate stretches while armed,
    WHEN the rangefinder analysis runs,
    THEN one warning counts the two intervals and their readings and spans from the first to the last failed reading.
    """
    statuses = [GOOD] * 10 + [GOOD, status, status, GOOD, GOOD, status, GOOD, GOOD, GOOD, GOOD]

    (warning,) = _warnings(_analyse(_log(statuses)))

    assert warning.message == (
        f"Rangefinder 1 reported {status_name} while armed for about 0.3 s in 2 interval(s), 3 of its 10 armed readings"
    )
    assert warning.timestamp_us == pytest.approx(1.1e6)
    assert warning.end_timestamp_us == pytest.approx(1.5e6)
    assert warning.instance == 0
    assert warning.related_step == RANGEFINDER_STEP


@pytest.mark.parametrize("radar_type", [39.0, 44.0])
def test_no_data_is_normal_for_radars_that_only_report_relative_motion(radar_type: float) -> None:
    """
    Accept NoData from the radars for which the pre-arm check accepts it.

    GIVEN an NRA24_CAN or HEXSOON_RADAR rangefinder with NoData and later NotConnected while armed,
    WHEN the rangefinder analysis runs,
    THEN only NotConnected is warned about, and the summary still shows the time in NoData.
    """
    statuses = [GOOD] * 14 + [NO_DATA] * 4 + [NOT_CONNECTED] * 2

    outcomes = _analyse(_log(statuses), {"RNGFND1_TYPE": radar_type})

    (warning,) = _warnings(outcomes)
    assert "reported NotConnected while armed" in warning.message
    assert "NoData 0.4 s (40.0 %)" in outcomes[0].message


def test_a_radar_does_not_hide_the_no_data_of_another_rangefinder() -> None:
    """
    Look at the type of the rangefinder that has NoData.

    GIVEN a second rangefinder that is a radar and a first one, a lidar, with NoData while armed,
    WHEN the rangefinder analysis runs,
    THEN the lidar is warned about.
    """
    outcomes = _analyse(_log([GOOD] * 15 + [NO_DATA] * 5), {"RNGFND1_TYPE": 20.0, "RNGFND2_TYPE": 39.0})

    (warning,) = _warnings(outcomes)
    assert warning.message.startswith("Rangefinder 1 reported NoData")


@pytest.mark.parametrize("arming_message", ["ARM", "POWR"])
def test_failures_in_two_flights_are_two_intervals(arming_message: str) -> None:
    """
    Separate the failures of two flights when the log has no readings between them, as with LOG_DISARMED at 0.

    GIVEN a rangefinder with NoData at the end of one flight and at the start of the next, and no reading in between,
    WHEN the rangefinder analysis runs,
    THEN the warning counts two intervals, whether the armed time comes from ARM or from POWR Safety.
    """
    times = [1.0, 1.1, 1.2, 1.3, 60.0, 60.1, 60.2, 60.3]
    statuses = [GOOD, GOOD, NO_DATA, NO_DATA, NO_DATA, GOOD, GOOD, GOOD]
    if arming_message == "ARM":
        log = _log(statuses, TimeUS=times, arm=((1.0, 1.0), (1.35, 0.0), (60.0, 1.0)))
    else:
        log = _with_safety(
            _log(statuses, TimeUS=times, arm=None), (1.0, SAFETY_ARMED), (1.35, SAFETY_DISARMED), (60.0, SAFETY_ARMED)
        )

    (warning,) = _warnings(_analyse(log))

    assert "in 2 interval(s), 3 of its 8 armed readings" in warning.message


def test_a_failure_while_disarmed_is_not_a_warning() -> None:
    """
    Ignore failures on the ground, which the pre-arm check already reports.

    GIVEN a rangefinder that reported NoData only before arming,
    WHEN the rangefinder analysis runs,
    THEN there is no warning.
    """
    assert not _warnings(_analyse(_log([NO_DATA] * 10 + [GOOD] * 10)))


def test_out_of_range_readings_are_reported_but_not_flagged() -> None:
    """
    Report out-of-range readings as information, because they are normal above the maximum range.

    GIVEN a rangefinder that was out of range high for half of the armed readings and out of range low for one,
    WHEN the rangefinder analysis runs,
    THEN the summary shows the time in each status and there is no warning.
    """
    statuses = [GOOD] * 10 + [OUT_OF_RANGE_LOW] + [GOOD] * 4 + [OUT_OF_RANGE_HIGH] * 5

    outcomes = _analyse(_log(statuses))

    assert not _warnings(outcomes)
    assert (
        "Rangefinder 1 time in each status while armed: OutOfRangeLow 0.1 s (10.0 %), OutOfRangeHigh 0.5 s (50.0 %), "
        "Good 0.4 s (40.0 %)"
    ) in [o.message for o in outcomes]


def test_power_saving_in_flight_is_reported_without_a_warning() -> None:
    """
    Name the PoweredDown status, but do not treat the power saving as a fault.

    GIVEN a rangefinder that was powered down above RNGFND1_PWRRNG for half of the armed readings,
    WHEN the rangefinder analysis runs,
    THEN the summary shows the time in PoweredDown and there is no warning.
    """
    outcomes = _analyse(_log([GOOD] * 15 + [POWERED_DOWN] * 5))

    assert not _warnings(outcomes)
    assert "Rangefinder 1 time in each status while armed: Good 0.5 s (50.0 %), PoweredDown 0.5 s (50.0 %)" in [
        o.message for o in outcomes
    ]


def test_user_is_told_when_a_rangefinder_has_no_armed_readings() -> None:
    """
    Say so when a bench log never armed.

    GIVEN RFND readings and an ARM log that never armed,
    WHEN the rangefinder analysis runs,
    THEN the user is told the rangefinder has no readings while armed.
    """
    outcomes = _analyse(_log([GOOD] * 5, arm=((0.0, 0.0),)))

    assert "Rangefinder 1 has no readings while armed" in [o.message for o in outcomes]


def test_a_log_that_starts_armed_counts_as_armed_until_the_first_disarm() -> None:
    """
    Treat the readings before a first disarm row as armed.

    GIVEN a log whose first ARM row disarms at 0.5 s and a rangefinder with NoData before then,
    WHEN the rangefinder analysis runs,
    THEN the NoData readings are warned about as armed.
    """
    statuses = [NO_DATA] * 5 + [GOOD] * 5

    (warning,) = _warnings(_analyse(_log(statuses, arm=((0.5, 0.0),))))

    assert "5 of its 5 armed readings" in warning.message


def test_without_arm_data_the_armed_time_comes_from_the_powr_safety_field() -> None:
    """
    Take the armed time from the POWR Safety field when the log has no ARM records.

    GIVEN a log without ARM records whose POWR Safety field shows the vehicle armed from 0.45 s to 0.75 s,
    and a rangefinder with NoData before, during and after that time,
    WHEN the rangefinder analysis runs,
    THEN only the NoData readings while armed are warned about and the reason says where the armed time came from.
    """
    statuses = [NO_DATA] * 6 + [GOOD] * 2 + [NO_DATA] * 2
    log = _with_safety(_log(statuses, arm=None), (0.25, SAFETY_DISARMED), (0.45, SAFETY_ARMED), (0.75, SAFETY_DISARMED))

    result = RangefinderLogAnalysis(log, _context()).analyse()

    assert result.available
    assert result.reason == "Rangefinder analysis complete; No ARM message; armed time taken from the POWR Safety field"
    (warning,) = _warnings(result.outcomes)
    assert "1 of its 3 armed readings" in warning.message


def test_readings_before_the_first_powr_record_take_its_armed_state() -> None:
    """
    Count the readings before the first POWR record as armed when that record is armed.

    GIVEN a log without ARM records that starts armed, whose first POWR record comes after the first RFND readings,
    WHEN the rangefinder analysis runs,
    THEN every reading counts as armed.
    """
    log = _with_safety(_log([NO_DATA] * 5, arm=None), (0.35, SAFETY_ARMED))

    (warning,) = _warnings(_analyse(log))

    assert "5 of its 5 armed readings" in warning.message


def test_arm_records_take_precedence_over_the_powr_safety_field() -> None:
    """
    Use the ARM records when the log has them.

    GIVEN a rangefinder with NoData, ARM records that never armed and a POWR Safety field that says armed,
    WHEN the rangefinder analysis runs,
    THEN nothing is warned about and the reason does not mention POWR.
    """
    log = _with_safety(_log([NO_DATA] * 5, arm=((0.0, 0.0),)), (0.0, SAFETY_ARMED))

    result = RangefinderLogAnalysis(log, _context()).analyse()

    assert not _warnings(result.outcomes)
    assert result.reason == "Rangefinder analysis complete"


def test_the_ground_clearance_is_compared_in_a_log_that_was_never_armed() -> None:
    """
    Compare the reading on the ground when only the POWR Safety field tells that the vehicle was disarmed.

    GIVEN a log without ARM records whose POWR Safety field is disarmed throughout, as after a failed arming attempt,
    and a rangefinder reading 0.50 m with a ground clearance of 0.10 m,
    WHEN the rangefinder analysis runs,
    THEN the ground clearance is warned about.
    """
    log = _with_safety(_log([GOOD] * 5, distances=[0.5] * 5, arm=None), (0.0, SAFETY_DISARMED))

    outcomes = _analyse(log, {"RNGFND1_GNDCLR": 0.1})

    (warning,) = _warnings(outcomes)
    assert warning.param_name == "RNGFND1_GNDCLR"
    assert "Rangefinder 1 has no readings while armed" in [o.message for o in outcomes]


def test_the_analysis_is_unavailable_without_arm_or_safety_data() -> None:
    """
    Refuse to guess the armed time.

    GIVEN RFND readings without ARM records or a POWR Safety field,
    WHEN the rangefinder analysis runs,
    THEN the analysis is unavailable and says the armed time is unknown.
    """
    result = RangefinderLogAnalysis(_log([GOOD] * 5, arm=None), _context()).analyse()

    assert not result.available
    assert result.reason == "No ARM message and no POWR Safety field, so the armed time is unknown"


def test_the_analysis_is_unavailable_without_rfnd_data() -> None:
    """
    Report missing RFND as unavailable.

    GIVEN a log without RFND records,
    WHEN the rangefinder analysis runs,
    THEN the analysis is unavailable.
    """
    result = RangefinderLogAnalysis(_log(None), _context()).analyse()

    assert not result.available
    assert result.reason == "No RFND data available for analysis"


def test_each_rangefinder_gets_its_own_findings() -> None:
    """
    Analyse every RFND instance separately, named like ArduPilot names them.

    GIVEN a downward rangefinder that is healthy and a forward rangefinder that lost data while armed,
    WHEN the rangefinder analysis runs,
    THEN only the second rangefinder is warned about, as rangefinder 2 with instance 1.
    """
    first = _log([GOOD] * 20)
    second = _log([GOOD] * 10 + [NO_DATA] * 10, instance=1, Orient=[float(FORWARD)] * 20)
    rows = np.concatenate([_rfnd_rows(first), _rfnd_rows(second)])
    first.add_message_columns("RFND", rows[np.argsort(rows["TimeUS"], kind="stable")])

    outcomes = _analyse(first)

    (warning,) = _warnings(outcomes)
    assert warning.message.startswith("Rangefinder 2 reported NoData")
    assert warning.instance == 1
    assert {outcome.instance for outcome in outcomes} == {0, 1}


# ---------------------------------------------------------------------------
# Signal quality
# ---------------------------------------------------------------------------


def test_signal_quality_is_not_reported_when_the_driver_does_not_report_it() -> None:
    """
    Leave out signal quality when the driver logs -1.

    GIVEN a rangefinder whose Quality is -1 in every reading,
    WHEN the rangefinder analysis runs,
    THEN no finding mentions signal quality.
    """
    outcomes = _analyse(_log([GOOD] * 20))

    assert not [outcome for outcome in outcomes if "signal quality" in outcome.message]


def test_user_sees_the_signal_quality_of_good_armed_readings() -> None:
    """
    Report the median and lowest signal quality of good readings while armed.

    GIVEN a rangefinder that reports quality, with a low value while disarmed and one unknown armed reading,
    WHEN the rangefinder analysis runs,
    THEN the quality finding uses only the good armed readings that report a quality.
    """
    quality = [5.0] * 10 + [90.0, 80.0, 70.0, -1.0, 100.0]

    outcomes = _analyse(_log([GOOD] * 15, Quality=quality))

    (finding,) = [outcome for outcome in outcomes if "signal quality" in outcome.message]
    assert finding.message == "Rangefinder 1 signal quality of good armed readings: median 85 %, lowest 70 %"
    assert finding.severity == "informational"


# ---------------------------------------------------------------------------
# Ground clearance
# ---------------------------------------------------------------------------


def test_user_sees_the_reading_on_the_ground_matches_the_ground_clearance() -> None:
    """
    Confirm a ground clearance that matches the reading before arming.

    GIVEN a downward rangefinder that read about 0.15 m before arming and RNGFND1_GNDCLR at 0.10 m,
    WHEN the rangefinder analysis runs,
    THEN the user is told the reading is within the tolerance of the parameter, with no warning.
    """
    distances = [0.14, 0.15, 0.16] * 3 + [0.15] + [3.0] * 10

    outcomes = _analyse(_log([GOOD] * 20, distances=distances), {"RNGFND1_GNDCLR": 0.10})

    assert not _warnings(outcomes)
    (finding,) = [outcome for outcome in outcomes if outcome.param_name == "RNGFND1_GNDCLR"]
    assert finding.message == (
        "Rangefinder 1 read a median of 0.15 m on the ground before arming, within 0.10 m of RNGFND1_GNDCLR (0.10 m)"
    )


def test_user_is_warned_when_the_ground_clearance_does_not_match_the_reading_on_the_ground() -> None:
    """
    Suggest the measured ground clearance, in metres from ArduPilot 4.7.

    GIVEN a downward rangefinder that read 0.32 m before arming and RNGFND1_GNDCLR at 0.10 m,
    WHEN the rangefinder analysis runs,
    THEN a warning names the parameter and suggests 0.32.
    """
    distances = [0.32] * 10 + [5.0] * 10

    (warning,) = _warnings(_analyse(_log([GOOD] * 20, distances=distances), {"RNGFND1_GNDCLR": 0.10}))

    assert warning.message == "Rangefinder 1 read a median of 0.32 m on the ground before arming, but RNGFND1_GNDCLR is 0.10 m"
    assert warning.param_name == "RNGFND1_GNDCLR"
    assert warning.suggested_value == pytest.approx(0.32)


@pytest.mark.parametrize(
    ("distance", "parameter", "value", "warnings"),
    [
        (0.4, "RNGFND1_GNDCLEAR", 30.0, 0),
        (0.41, "RNGFND1_GNDCLEAR", 30.0, 1),
        (float(np.float32(0.2)), "RNGFND1_GNDCLR", float(np.float32(0.1)), 0),
        (float(np.float32(0.21)), "RNGFND1_GNDCLR", float(np.float32(0.1)), 1),
    ],
)
def test_a_difference_of_exactly_the_tolerance_is_not_a_warning(
    distance: float, parameter: str, value: float, warnings: int
) -> None:
    """
    Do not let floating-point rounding turn a difference of 0.10 m into a warning.

    GIVEN a reading on the ground that differs from the ground clearance by 0.10 m or by 0.11 m,
    in centimetres or as the float32 metres ArduPilot 4.7 logs,
    WHEN the rangefinder analysis runs,
    THEN only the difference of 0.11 m is warned about.
    """
    outcomes = _analyse(_log([GOOD] * 20, distances=[distance] * 20), {parameter: value})

    assert len(_warnings(outcomes)) == warnings


def test_readings_after_landing_are_not_compared_with_the_ground_clearance() -> None:
    """
    Use only the readings before the first arming, because the vehicle may land on uneven ground.

    GIVEN a rangefinder that read 0.10 m before arming at 0.5 s and 0.80 m after landing and disarming at 1 s,
    WHEN the rangefinder analysis runs against RNGFND1_GNDCLR at 0.10 m,
    THEN the readings after landing do not cause a warning.
    """
    log = _log([GOOD] * 20, distances=[0.10] * 5 + [5.0] * 5 + [0.80] * 10, arm=((0.5, 1.0), (1.0, 0.0)))

    outcomes = _analyse(log, {"RNGFND1_GNDCLR": 0.10})

    assert not _warnings(outcomes)
    assert "Rangefinder 1 read a median of 0.10 m on the ground before arming" in outcomes[-1].message


@pytest.mark.parametrize("arming_message", ["ARM", "POWR"])
def test_readings_after_a_flight_without_rangefinder_data_are_not_readings_before_arming(arming_message: str) -> None:
    """
    Do not suggest a ground clearance measured after landing when the first flight has no rangefinder readings.

    GIVEN a flight from 1 s to 50 s without RFND rows, as when its LOG_BITMASK bit is set only afterwards,
    and a rangefinder that reads 0.80 m from 60 s, on the ground after landing,
    WHEN the rangefinder analysis runs against RNGFND1_GNDCLR at 0.10 m,
    THEN the ground clearance is not compared, whether the armed time comes from ARM or from POWR Safety.
    """
    times = [round(60.0 + 0.1 * i, 1) for i in range(10)]
    if arming_message == "ARM":
        log = _log([GOOD] * 10, distances=[0.80] * 10, TimeUS=times, arm=((1.0, 1.0), (50.0, 0.0)))
    else:
        log = _with_safety(
            _log([GOOD] * 10, distances=[0.80] * 10, TimeUS=times, arm=None),
            (0.0, SAFETY_DISARMED),
            (1.0, SAFETY_ARMED),
            (50.0, SAFETY_DISARMED),
        )

    outcomes = _analyse(log, {"RNGFND1_GNDCLR": 0.10})

    assert not _warnings(outcomes)
    assert "Rangefinder 1 has no good readings before arming" in outcomes[-1].message


def test_a_gap_in_the_log_does_not_count_as_time_in_a_status() -> None:
    """
    Count the time of the logged readings only.

    GIVEN ten armed readings 0.1 s apart with a 60 s gap in the middle,
    WHEN the rangefinder analysis runs,
    THEN the time in the status is 1.0 s, without the gap.
    """
    times = [round(0.1 * i + (60.0 if i >= 5 else 0.0), 1) for i in range(10)]

    outcomes = _analyse(_log([GOOD] * 10, arm=((0.0, 1.0),), TimeUS=times))

    assert outcomes[0].message == "Rangefinder 1 time in each status while armed: Good 1.0 s (100.0 %)"


def test_user_is_warned_about_the_ground_clearance_of_firmware_before_4_7_in_centimetres() -> None:
    """
    Read the 4.6 schema, where Dist is centimetres with a fixed-point multiplier, and suggest GNDCLEAR in centimetres.

    GIVEN a 4.6 log whose RFND Dist is a uint16 in cm, a reading of 32 cm before arming and RNGFND1_GNDCLEAR at 10 cm,
    WHEN the rangefinder analysis runs,
    THEN the warning shows metres and suggests 32 cm, and its evidence has the parameter in its own unit.
    """
    n = 20
    fields = ["TimeUS", "Instance", "Dist", "Stat", "Orient", "Quality"]
    rows = np.array(
        [(i * 100_000, 0, 32 if i < 10 else 500, GOOD, DOWN, -1) for i in range(n)],
        dtype=[("TimeUS", "u8"), ("Instance", "u1"), ("Dist", "u2"), ("Stat", "u1"), ("Orient", "u1"), ("Quality", "i1")],
    )
    schema = MessageSchema(
        name="RFND",
        msg_type=1,
        length=0,
        format="QBCBBb",
        fields=fields,
        stored_units=["us", "", "cm", "", "", "%"],
        scaled_units=["s", "", "m", "", "", "%"],
        multipliers=[1e-6, None, 0.01, None, None, None],
        multipliers_applied_at_ingest=[False] * len(fields),
    )
    log = _log(None)
    log.add_message_columns("RFND", rows, schema)

    (warning,) = _warnings(_analyse(log, {"RNGFND1_GNDCLEAR": 10.0}))

    assert warning.message == (
        "Rangefinder 1 read a median of 0.32 m on the ground before arming, but RNGFND1_GNDCLEAR is 0.10 m"
    )
    assert warning.suggested_value == 32.0
    assert warning.evidence == {"RNGFND1_GNDCLEAR": 10.0, "readings": 10.0}


def test_no_value_is_suggested_outside_the_parameter_range() -> None:
    """
    Warn without a suggestion when the reading on the ground is beyond the documented parameter range.

    GIVEN a downward rangefinder that read 2 m before arming and RNGFND1_GNDCLR at 0.10 m (range 0.05 to 1.5 m),
    WHEN the rangefinder analysis runs,
    THEN the warning has no suggested value.
    """
    (warning,) = _warnings(_analyse(_log([GOOD] * 20, distances=[2.0] * 20), {"RNGFND1_GNDCLR": 0.10}))

    assert warning.suggested_value is None


def test_the_ground_clearance_of_a_forward_facing_rangefinder_is_not_compared() -> None:
    """
    Compare the ground clearance only for a rangefinder facing down, the only one ArduPilot applies it to.

    GIVEN a forward-facing rangefinder that read 0.32 m before arming and RNGFND1_GNDCLR at 0.10 m,
    WHEN the rangefinder analysis runs,
    THEN no finding mentions the ground clearance.
    """
    log = _log([GOOD] * 20, distances=[0.32] * 20, Orient=[float(FORWARD)] * 20)

    outcomes = _analyse(log, {"RNGFND1_GNDCLR": 0.10})

    assert not [outcome for outcome in outcomes if outcome.param_name == "RNGFND1_GNDCLR"]


def test_the_orientation_parameter_is_used_when_rfnd_has_no_orient_field() -> None:
    """
    Fall back to RNGFNDn_ORIENT when the log's RFND schema has no Orient field.

    GIVEN RFND without Orient, RNGFND1_ORIENT facing down and a mismatching ground clearance,
    WHEN the rangefinder analysis runs,
    THEN the ground clearance is compared.
    """
    log = _log([GOOD] * 20, distances=[0.32] * 20, omit=("Orient",))

    (warning,) = _warnings(_analyse(log, {"RNGFND1_ORIENT": float(DOWN), "RNGFND1_GNDCLR": 0.10}))

    assert warning.param_name == "RNGFND1_GNDCLR"


def test_user_is_told_when_there_are_no_good_readings_on_the_ground() -> None:
    """
    Say why the ground clearance was not compared when the log has no good disarmed readings.

    GIVEN a downward rangefinder logged only while armed and RNGFND1_GNDCLR in the log,
    WHEN the rangefinder analysis runs,
    THEN an informational finding says its reading on the ground was not compared.
    """
    outcomes = _analyse(_log([GOOD] * 10, arm=((0.0, 1.0),)), {"RNGFND1_GNDCLR": 0.10})

    (finding,) = [outcome for outcome in outcomes if outcome.param_name == "RNGFND1_GNDCLR"]
    assert finding.severity == "informational"
    assert "no good readings before arming" in finding.message


def test_the_tenth_rangefinder_uses_the_rngfnda_parameters() -> None:
    """
    Name the tenth rangefinder A, like ArduPilot's RNGFNDA_ parameters.

    GIVEN the tenth rangefinder (instance 9) reading 0.32 m on the ground and RNGFNDA_GNDCLR at 0.10 m,
    WHEN the rangefinder analysis runs,
    THEN the warning is about rangefinder A and RNGFNDA_GNDCLR.
    """
    (warning,) = _warnings(_analyse(_log([GOOD] * 20, distances=[0.32] * 20, instance=9), {"RNGFNDA_GNDCLR": 0.10}))

    assert warning.message.startswith("Rangefinder A read a median of 0.32 m")
    assert warning.param_name == "RNGFNDA_GNDCLR"


def test_a_rangefinder_without_a_logged_ground_clearance_is_not_compared() -> None:
    """
    Skip the comparison when neither ground clearance parameter is in the log.

    GIVEN a downward rangefinder and no RNGFND1_GNDCLR or RNGFND1_GNDCLEAR,
    WHEN the rangefinder analysis runs,
    THEN only the status summary is reported.
    """
    outcomes = _analyse(_log([GOOD] * 20))

    assert [outcome.message for outcome in outcomes] == ["Rangefinder 1 time in each status while armed: Good 1.0 s (100.0 %)"]


def test_the_temperature_field_of_newer_firmware_does_not_change_the_analysis() -> None:
    """
    Accept the RFND schema of ArduPilot master, which adds a Temp field.

    GIVEN RFND records with a Temp field,
    WHEN the rangefinder availability and analysis run,
    THEN the data is available and analysed as before.
    """
    log = _log([GOOD] * 20, Temp=[20.0] * 20)

    assert RangefinderLogAvailabilityModel(log, _context()).check().available
    assert RangefinderLogAnalysis(log, _context()).analyse().available


def test_variable_rfnd_intervals_preserve_elapsed_armed_durations() -> None:
    """
    Measure armed status durations from actual elapsed intervals rather than count times median spacing.

    GIVEN armed RFND rows with the variable 0.05/0.15/0.20 s cadence observed in real multi-rangefinder
    logs (discuss.ardupilot.org/t/142428, t142428_1.bin), where 6 of 10 intervals are 0.05 s (median 0.05 s)
    but the 5 NoData readings span 0.70 s out of 1.00 s total,
    WHEN the rangefinder analysis runs,
    THEN the summary and warning report the elapsed durations and time-weighted shares (0.7 s / 70.0 %, 0.3 s / 30.0 %).
    """
    times = [0.00, 0.05, 0.10, 0.15, 0.20, 0.25, 0.30, 0.45, 0.65, 0.80, 0.95]
    statuses = [GOOD] * 6 + [NO_DATA] * 5

    outcomes = _analyse(_log(statuses, TimeUS=times, arm=((0.0, 1.0),)))

    assert outcomes[0].message == ("Rangefinder 1 time in each status while armed: NoData 0.7 s (70.0 %), Good 0.3 s (30.0 %)")
    (warning,) = _warnings(outcomes)
    assert "NoData while armed for about 0.7 s in 1 interval(s), 5 of its 11 armed readings" in warning.message


def test_single_reading_per_armed_period_does_not_count_the_gap_between_flights() -> None:
    """
    Avoid turning an inter-flight gap into an armed duration when each flight has one reading.

    GIVEN two flights 59 s apart with one armed RFND reading in each flight,
    WHEN the rangefinder analysis runs,
    THEN the reported duration is 0.0 s rather than counting the 59 s gap.
    """
    log = _log([GOOD, GOOD], TimeUS=[1.0, 60.0], arm=((0.5, 1.0), (1.5, 0.0), (59.5, 1.0)))

    outcomes = _analyse(log)

    assert outcomes[0].message == "Rangefinder 1 time in each status while armed: Good 0.0 s (100.0 %)"


# ---------------------------------------------------------------------------
# Registration and configuration step lookup
# ---------------------------------------------------------------------------


def test_rangefinder_analysis_is_registered_and_runs_in_the_log_report() -> None:
    """
    Show rangefinder findings in the log analysis report.

    GIVEN a log with a rangefinder that lost data while armed,
    WHEN the full log analysis runs,
    THEN the rangefinder subsystem uses the rangefinder models, shows the Rangefinder component and warns once.
    """
    spec = next(spec for spec in LOG_ANALYSIS_SUBSYSTEMS if spec.key == "rangefinder")
    assert spec.availability_model is RangefinderLogAvailabilityModel
    assert spec.analysis_model is RangefinderLogAnalysis
    assert spec.component_keys == ("Rangefinder",)

    summary = analyze_log(_log([GOOD] * 10 + [NO_DATA] * 10), _context({"RNGFND1_TYPE": 20.0}))

    availability, analysis = next(
        pair for pair in summary.paired_availability_and_analysis_results() if pair[0].subsystem_key == "rangefinder"
    )
    assert availability.available
    assert analysis is not None
    assert [outcome.severity for outcome in analysis.outcomes] == ["informational", "warning"]


@pytest.mark.parametrize(
    ("vehicle", "rangefinder_step"),
    [
        ("ArduCopter", RANGEFINDER_STEP),
        ("ArduPlane", RANGEFINDER_STEP),
        ("Rover", RANGEFINDER_STEP),
        ("Heli", ""),
    ],
)
def test_the_range_finder_step_is_found_in_the_shipped_configuration_steps(vehicle: str, rangefinder_step: str) -> None:
    """
    Resolve the step from each vehicle's real configuration steps.

    GIVEN the configuration steps shipped with the application for a vehicle type,
    WHEN the rangefinder availability check runs,
    THEN it links that vehicle's range finder step, and no step on Heli, which has none.
    """
    steps_file = Path(__file__).parents[2] / "ardupilot_methodic_configurator" / f"configuration_steps_{vehicle}.json"
    steps = json.loads(steps_file.read_text(encoding="utf-8"))["steps"]
    context = LogAnalysisContext(parameters={}, configuration_steps=steps, apm_doc=None)

    result = RangefinderLogAvailabilityModel(_log([GOOD] * 2), context).check()

    assert result.related_step == rangefinder_step
