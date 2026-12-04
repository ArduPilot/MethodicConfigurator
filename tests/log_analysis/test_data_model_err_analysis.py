#!/usr/bin/env python3

"""
Behavior-driven tests for the ERR subsystem error and failsafe log analysis.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2026 PhysicalFleet <360193358+physicalfleet-dev-team@users.noreply.github.com>

SPDX-License-Identifier: GPL-3.0-or-later
"""

import numpy as np
import pytest

from ardupilot_methodic_configurator.log_analysis.data_model_availability_err import (
    ERR_SUBSYSTEMS,
    ErrLogAnalysis,
    ErrLogAvailabilityModel,
)
from ardupilot_methodic_configurator.log_analysis.data_model_log_analysis import LOG_ANALYSIS_SUBSYSTEMS, analyze_log
from ardupilot_methodic_configurator.log_analysis.data_model_log_analysis_context import LogAnalysisContext
from ardupilot_methodic_configurator.log_analysis.data_model_log_data import LogData

RADIO_FAILSAFE = 5
BATTERY_FAILSAFE = 6
FENCE = 9
FLIGHT_MODE = 10
GPS = 11
EKF_CHECK = 16
ADSB_FAILSAFE = 20
EKF_PRIMARY = 24

COPTER_MODES_DOC = {"FLTMODE1": {"values": {"0": "Stabilize", "5": "Loiter", "6": "RTL"}}}


def _context(parameters: dict[str, float] | None = None, apm_doc: dict | None = None) -> LogAnalysisContext:
    steps: dict[str, dict[str, dict[str, dict[str, str]]]] = {
        "11_initial_atc.param": {"forced_parameters": {"FS_THR_ENABLE": {}}, "derived_parameters": {}}
    }
    return LogAnalysisContext(parameters=parameters or {}, configuration_steps=steps, apm_doc=apm_doc)


def _array(**fields: list[float]) -> np.ndarray:
    """Build a structured array with one float column per keyword."""
    return np.array(list(zip(*fields.values(), strict=True)), dtype=[(name, "f8") for name in fields])


def _log(*errors: tuple[float, float, float], modes: tuple[tuple[float, float], ...] = ()) -> LogData:
    """Build a log with ERR records given as (time in seconds, Subsys, ECode) and MODE changes as (time, ModeNum)."""
    log = LogData()
    if errors:
        log.add_message_columns(
            "ERR",
            _array(
                TimeUS=[time_s for time_s, _subsys, _code in errors],
                Subsys=[subsys for _time_s, subsys, _code in errors],
                ECode=[code for _time_s, _subsys, code in errors],
            ),
        )
    if modes:
        log.add_message_columns(
            "MODE", _array(TimeUS=[time_s for time_s, _mode in modes], ModeNum=[mode for _time_s, mode in modes])
        )
    return log


def test_user_sees_a_clean_result_when_no_errors_were_logged() -> None:
    """
    Report a flight without subsystem errors as a clean result.

    GIVEN a log without ERR records,
    WHEN the error analysis runs,
    THEN it is available, has no findings and says that no errors were logged.
    """
    result = ErrLogAnalysis(_log(), _context()).analyse()

    assert result.available
    assert not result.outcomes
    assert result.reason == "No errors or failsafes logged during this flight"


def test_user_sees_how_long_a_failsafe_lasted_and_which_parameter_to_review() -> None:
    """
    Pair a failsafe with its recovery and point to the parameter that configures it.

    GIVEN a radio failsafe at 10 s that is resolved at 13.5 s, and a log with FS_THR_ENABLE,
    WHEN the error analysis runs,
    THEN one critical finding spans both times, states the duration and links FS_THR_ENABLE and its configuration step.
    """
    log = _log((10.0, RADIO_FAILSAFE, 1), (13.5, RADIO_FAILSAFE, 0))

    result = ErrLogAnalysis(log, _context({"FS_THR_ENABLE": 1.0})).analyse()

    assert result.reason == "1 error or failsafe event(s) logged during this flight"
    (outcome,) = result.outcomes
    assert outcome.message == (
        "Radio failsafe: failsafe triggered, resolved after 3.5 s. Review FS_THR_ENABLE and related settings."
    )
    assert outcome.timestamp_us == pytest.approx(10e6)
    assert outcome.end_timestamp_us == pytest.approx(13.5e6)
    assert outcome.severity == "critical"
    assert outcome.param_name == "FS_THR_ENABLE"
    assert outcome.related_step == "11_initial_atc.param"
    assert outcome.suggested_value is None
    assert outcome.evidence == {"Subsys": 5.0, "ECode": 1.0}


def test_user_sees_errors_without_a_logged_recovery() -> None:
    """
    Flag an error that did not recover during the log.

    GIVEN a GPS glitch without a later resolution and no logged GPS parameters,
    WHEN the error analysis runs,
    THEN the finding says that no recovery was logged and does not reference a parameter.
    """
    (outcome,) = ErrLogAnalysis(_log((42.0, GPS, 2)), _context()).analyse().outcomes

    assert outcome.message == "GPS: GPS glitch, no recovery logged before the end of the log"
    assert outcome.end_timestamp_us is None
    assert outcome.param_name is None
    assert outcome.related_step is None
    assert outcome.severity == "warning"


def test_subsystems_that_never_log_a_recovery_get_no_end_of_log_remark() -> None:
    """
    Do not claim an error lasted until the end of the log when the firmware never logs its recovery.

    GIVEN a battery failsafe, which ArduPilot never logs as resolved,
    WHEN the error analysis runs,
    THEN the finding has no duration and no end-of-log remark.
    """
    (outcome,) = ErrLogAnalysis(_log((80.0, BATTERY_FAILSAFE, 1)), _context()).analyse().outcomes

    assert outcome.message == "Battery failsafe: failsafe triggered"
    assert outcome.end_timestamp_us is None


def test_user_sees_flight_mode_names_for_failed_mode_changes_and_the_active_mode() -> None:
    """
    Name the flight mode that could not be entered and the mode active at the time.

    GIVEN a log in Loiter whose ERR records report a failed change to Stabilize (ECode 0),
    WHEN the error analysis runs with the vehicle's flight-mode documentation,
    THEN ECode 0 is reported as a mode number rather than treated as a resolution.
    """
    log = _log((20.0, FLIGHT_MODE, 0), modes=((5.0, 0), (15.0, 5)))

    (outcome,) = ErrLogAnalysis(log, _context(apm_doc=COPTER_MODES_DOC)).analyse().outcomes

    assert outcome.message == "Flight mode change failed: could not enter Stabilize (in Loiter)"


def test_mode_numbers_are_shown_when_the_mode_names_are_unknown() -> None:
    """
    Fall back to mode numbers without parameter documentation.

    GIVEN a failed change to mode 6 before the first MODE record, without flight-mode documentation,
    WHEN the error analysis runs,
    THEN the mode is reported by number and no active mode is claimed.
    """
    log = _log((2.0, FLIGHT_MODE, 6), modes=((5.0, 0),))

    (outcome,) = ErrLogAnalysis(log, _context()).analyse().outcomes

    assert outcome.message == "Flight mode change failed: could not enter mode 6"


@pytest.mark.parametrize(
    ("apm_doc", "modes", "expected"),
    [
        ({"MODE1": {"values": {"11": "RTL"}}}, ((0.0, 11),), "could not enter RTL (in RTL)"),
        (COPTER_MODES_DOC, ((0.0, 3),), "could not enter mode 11 (in mode 3)"),
        (COPTER_MODES_DOC, ((0.0, float("nan")),), "could not enter mode 11"),
    ],
)
def test_mode_names_come_from_the_vehicle_flight_mode_parameter_documentation(
    apm_doc: dict[str, dict[str, dict[str, str]]], modes: tuple[tuple[float, float], ...], expected: str
) -> None:
    """
    Use the flight-mode names documented for the logged vehicle.

    GIVEN Rover (MODE1) or Copter (FLTMODE1) flight-mode documentation and a failed change to mode 11,
    WHEN the error analysis runs,
    THEN documented modes are named, other modes are shown by number and unreadable MODE records are ignored.
    """
    log = _log((10.0, FLIGHT_MODE, 11), modes=modes)

    (outcome,) = ErrLogAnalysis(log, _context(apm_doc=apm_doc)).analyse().outcomes

    assert outcome.message == f"Flight mode change failed: {expected}"


def test_user_sees_ekf_lane_changes_as_informational() -> None:
    """
    Report EKF primary lane changes, including lane 0, as information.

    GIVEN EKF primary lane changes to lane 1 and back to lane 0,
    WHEN the error analysis runs,
    THEN both changes are informational findings in time order.
    """
    log = _log((30.0, EKF_PRIMARY, 1), (31.0, EKF_PRIMARY, 0))

    outcomes = ErrLogAnalysis(log, _context()).analyse().outcomes

    assert [outcome.message for outcome in outcomes] == [
        "EKF primary lane changed: lane 1 is now primary",
        "EKF primary lane changed: lane 0 is now primary",
    ]
    assert {outcome.severity for outcome in outcomes} == {"informational"}


def test_user_sees_which_fences_were_breached() -> None:
    """
    Decode the fence breach bitmask.

    GIVEN a breach of the maximum altitude and polygon fences that is cleared later,
    WHEN the error analysis runs,
    THEN the finding names both fences and the time until the breach cleared.
    """
    log = _log((50.0, FENCE, 1 | 4), (52.0, FENCE, 0))

    (outcome,) = ErrLogAnalysis(log, _context()).analyse().outcomes

    assert outcome.message == "Fence breach: maximum altitude, polygon fence breached, resolved after 2.0 s"


def test_unknown_subsystems_and_codes_are_reported_with_their_numbers() -> None:
    """
    Keep errors from newer firmware visible.

    GIVEN an unknown subsystem, an unknown code of a known subsystem and an unknown fence type,
    WHEN the error analysis runs,
    THEN all are reported with their raw numbers instead of being dropped.
    """
    log = _log((1.0, 99, 7), (2.0, GPS, 9), (3.0, FENCE, 16))

    outcomes = ErrLogAnalysis(log, _context()).analyse().outcomes

    assert [outcome.message for outcome in outcomes] == [
        "Unknown subsystem 99 logged error code 7",
        "GPS: error code 9, no recovery logged before the end of the log",
        "Fence breach: error code 16, no recovery logged before the end of the log",
    ]
    assert outcomes[0].severity == "warning"
    assert outcomes[0].evidence == {"Subsys": 99.0, "ECode": 7.0}


def test_records_are_analysed_in_time_order_and_orphan_recoveries_are_ignored() -> None:
    """
    Tolerate unsorted records and recoveries of errors that started before the log.

    GIVEN an unsorted log with a GPS recovery without an earlier glitch and a glitch that recovers later,
    WHEN the error analysis runs,
    THEN only the glitch is reported, paired with the recovery that follows it.
    """
    log = _log((12.0, GPS, 0), (3.0, GPS, 0), (10.0, GPS, 2))

    (outcome,) = ErrLogAnalysis(log, _context()).analyse().outcomes

    assert outcome.message == "GPS: GPS glitch, resolved after 2.0 s"
    assert outcome.timestamp_us == pytest.approx(10e6)


def test_user_sees_adsb_failsafes_in_which_no_avoidance_action_was_taken() -> None:
    """
    Report ADS-B failsafes that ArduPilot logs with ECode 0 instead of treating them as recoveries.

    GIVEN an RTL avoidance at 10 s that ends at 15 s, a failsafe at 30 s whose mode change failed (ECode 0) and that
    ends at 32 s, and a failsafe in a mode that takes no action, logged only by its end (ECode 0) at 50 s,
    WHEN the error analysis runs,
    THEN the RTL avoidance is reported with its duration, and every ECode 0 record that ends no logged avoidance
    action is reported as a failsafe without an avoidance action, without an end-of-log remark.
    """
    log = _log(
        (10.0, ADSB_FAILSAFE, 5),
        (15.0, ADSB_FAILSAFE, 0),
        (30.0, ADSB_FAILSAFE, 0),
        (32.0, ADSB_FAILSAFE, 0),
        (50.0, ADSB_FAILSAFE, 0),
    )

    result = ErrLogAnalysis(log, _context()).analyse()

    assert [outcome.message for outcome in result.outcomes] == [
        "ADS-B failsafe: returning to launch to avoid a collision, resolved after 5.0 s",
        "ADS-B failsafe: no avoidance action taken",
        "ADS-B failsafe: no avoidance action taken",
        "ADS-B failsafe: no avoidance action taken",
    ]
    assert [outcome.timestamp_us for outcome in result.outcomes] == pytest.approx([10e6, 30e6, 32e6, 50e6])
    assert all(outcome.end_timestamp_us is None for outcome in result.outcomes[1:])
    assert all(outcome.evidence == {"Subsys": 20.0, "ECode": 0.0} for outcome in result.outcomes[1:])


@pytest.mark.parametrize(
    ("vehicle_type", "expected_message"),
    [
        ("ArduCopter", "EKF check: bad EKF variance, no recovery logged before the end of the log"),
        ("ArduSub", "EKF check: bad EKF variance"),
    ],
)
def test_ekf_check_end_of_log_remark_depends_on_whether_the_vehicle_logs_the_recovery(
    vehicle_type: str, expected_message: str
) -> None:
    """
    Only say an EKF check error lasted until the end of the log when the vehicle would have logged its recovery.

    GIVEN an EKF check error without a later resolution, logged by Copter (which logs the recovery) or by Sub (which
    never does),
    WHEN the error analysis runs,
    THEN only the Copter finding has the end-of-log remark.
    """
    log = _log((20.0, EKF_CHECK, 2))
    log.vehicle_type = vehicle_type

    (outcome,) = ErrLogAnalysis(log, _context()).analyse().outcomes

    assert outcome.message == expected_message
    assert outcome.end_timestamp_us is None


def test_records_with_non_finite_values_are_skipped_and_counted() -> None:
    """
    Skip ERR records whose scaled values cannot be shown or paired, and say so.

    GIVEN ERR records where one radio failsafe has a non-finite time (e.g. a corrupt TimeUS multiplier) and one GPS
    record has a non-finite ECode,
    WHEN the error analysis runs,
    THEN only the valid failsafe and its recovery are analysed and the result counts the skipped records.
    """
    log = _log(
        (float("nan"), RADIO_FAILSAFE, 1),
        (10.0, RADIO_FAILSAFE, 1),
        (12.0, RADIO_FAILSAFE, 0),
        (float("inf"), GPS, 2),
        (14.0, GPS, float("nan")),
    )

    result = ErrLogAnalysis(log, _context()).analyse()

    (outcome,) = result.outcomes
    assert outcome.message == "Radio failsafe: failsafe triggered, resolved after 2.0 s"
    assert result.reason == (
        "1 error or failsafe event(s) logged during this flight; 3 ERR record(s) with non-finite values skipped"
    )


def test_analysis_is_unavailable_when_err_fields_are_missing() -> None:
    """
    Do not guess the meaning of incomplete ERR records.

    GIVEN ERR records without the ECode field,
    WHEN the error analysis runs,
    THEN it is unavailable and explains which fields are required.
    """
    log = LogData()
    log.add_message_columns("ERR", _array(TimeUS=[1.0], Subsys=[5.0]))

    result = ErrLogAnalysis(log, _context()).analyse()

    assert not result.available
    assert result.reason == "ERR records lack the TimeUS, Subsys or ECode fields"


def test_every_documented_subsystem_has_a_name_and_severity() -> None:
    """Every known subsystem has a display name and a severity understood by the report."""
    assert all(subsystem.name for subsystem in ERR_SUBSYSTEMS.values())
    assert {subsystem.severity for subsystem in ERR_SUBSYSTEMS.values()} <= {"informational", "warning", "critical"}


def test_err_analysis_is_registered_and_runs_in_the_log_report() -> None:
    """
    Show error and failsafe findings in the log analysis report.

    GIVEN a log with a radio failsafe,
    WHEN the full log analysis runs,
    THEN the ERR subsystem uses the ERR availability and analysis models and reports the failsafe.
    """
    spec = next(spec for spec in LOG_ANALYSIS_SUBSYSTEMS if spec.key == "err")
    assert spec.availability_model is ErrLogAvailabilityModel
    assert spec.analysis_model is ErrLogAnalysis

    summary = analyze_log(_log((10.0, RADIO_FAILSAFE, 1)), _context())

    _availability, analysis = next(
        pair for pair in summary.paired_availability_and_analysis_results() if pair[0].subsystem_key == "err"
    )
    assert analysis is not None
    assert [outcome.message for outcome in analysis.outcomes] == [
        "Radio failsafe: failsafe triggered, no recovery logged before the end of the log"
    ]
