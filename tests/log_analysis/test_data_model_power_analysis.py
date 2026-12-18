#!/usr/bin/env python3

"""
Behavior-driven tests for the POWR board power availability and analysis models.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2026 Arcco Chakraborty <f20250719@pilani.bits-pilani.ac.in>

SPDX-License-Identifier: GPL-3.0-or-later
"""

import json
from pathlib import Path

import numpy as np
import pytest

from ardupilot_methodic_configurator.log_analysis.data_model_availability_power import (
    PowerLogAnalysis,
    PowerLogAvailabilityModel,
)
from ardupilot_methodic_configurator.log_analysis.data_model_log_analysis import LOG_ANALYSIS_SUBSYSTEMS, analyze_log
from ardupilot_methodic_configurator.log_analysis.data_model_log_analysis_context import LogAnalysisContext
from ardupilot_methodic_configurator.log_analysis.data_model_log_data import LogData
from ardupilot_methodic_configurator.log_analysis.data_model_parameter_history import ParameterChange, ParameterHistory

# POWR.Safety: safety switch state 2 (SAFETY_ARMED) plus bit 2 while the vehicle is armed
SAFETY_SWITCH_ARMED = 2.0
SAFETY_SWITCH_ARMED_VEHICLE_ARMED = 6.0

BATTERY_MONITOR_STEP = "09_battery_monitor.param"

# POWR is documented by two steps in the real ArduCopter, ArduPlane and Rover configuration steps
STEPS: dict = {
    BATTERY_MONITOR_STEP: {
        "derived_parameters": {"BATT_MONITOR": {}},
        "related_bin_messages": {"BAT": {"name": "Battery"}, "POWR": {"name": "Power monitor", "required": False}},
    },
    "25_motor_notch_filter_setup.param": {
        "related_bin_messages": {"IMU": {"name": "IMU"}, "POWR": {"name": "Power monitor", "required": False}},
    },
}

LOG_BITMASK_DOC = {"LOG_BITMASK": {"fields": {"Bitmask": "0:Fast Attitude,3:System Performance,9:Battery Monitor"}}}


def _context(parameters: dict[str, float] | None = None, apm_doc: dict | None = None) -> LogAnalysisContext:
    return LogAnalysisContext(parameters=parameters or {}, configuration_steps=STEPS, apm_doc=apm_doc)


def _array(**fields: list[float]) -> np.ndarray:
    """Build a structured array with one float column per keyword."""
    return np.array(list(zip(*fields.values(), strict=True)), dtype=[(name, "f8") for name in fields])


def _log(
    vcc: list[float] | None,
    *,
    arm: tuple[tuple[float, float], ...] | None = ((0.0, 1.0),),
    omit: tuple[str, ...] = (),
    **fields: list[float],
) -> LogData:
    """
    Build a log with POWR samples and ARM rows given as (time in seconds, ArmState).

    POWR fields default to 10 Hz TimeUS (in seconds) and VServo 0 V; pass TimeUS, VServo or Safety to override or
    add them, and omit to drop fields.
    The default ARM row arms the vehicle at 0 s and never disarms, so every sample is armed.
    """
    log = LogData()
    if vcc is not None:
        n = len(vcc)
        columns = {
            "TimeUS": [round(0.1 * i, 1) for i in range(n)],
            "Vcc": vcc,
            "VServo": [0.0] * n,
        }
        columns.update(fields)
        log.add_message_columns("POWR", _array(**{name: values for name, values in columns.items() if name not in omit}))
    if arm:
        log.add_message_columns(
            "ARM", _array(TimeUS=[time_s for time_s, _state in arm], ArmState=[state for _time_s, state in arm])
        )
    return log


def _history_context(parameter: str, initial: float, change_time_s: float, new_value: float) -> LogAnalysisContext:
    """Build a context whose parameter history changes one parameter during the log."""
    history = ParameterHistory(
        initial_values={parameter: initial}, changes={parameter: (ParameterChange(change_time_s, new_value),)}
    )
    return LogAnalysisContext(
        parameters=history.latest_values, configuration_steps=STEPS, apm_doc=None, parameter_history=history
    )


def _messages(log: LogData, parameters: dict[str, float] | None = None) -> list[str]:
    return [outcome.message for outcome in PowerLogAnalysis(log, _context(parameters)).analyse().outcomes]


# ---------------------------------------------------------------------------
# Availability
# ---------------------------------------------------------------------------


def test_user_sees_power_data_is_ready_for_analysis() -> None:
    """
    Report readable POWR data as available and link it to the Battery Monitor step.

    GIVEN a log with complete POWR records,
    WHEN the power availability check runs,
    THEN the data is available without issues, named after the configuration steps and linked to the Battery Monitor
    step, even though two steps document POWR.
    """
    result = PowerLogAvailabilityModel(_log([5.0, 5.0, 5.0]), _context()).check()

    assert result.available
    assert not result.issues
    assert result.name == "Power monitor"
    assert result.related_step == BATTERY_MONITOR_STEP


def test_user_is_told_to_enable_the_battery_monitor_log_bit_when_powr_is_missing() -> None:
    """
    Explain that POWR shares the Battery Monitor LOG_BITMASK bit and offer the fix.

    GIVEN a log without POWR records and LOG_BITMASK bit 9 cleared,
    WHEN the power availability check runs,
    THEN the data is unavailable and the issue suggests setting bit 9, in the Battery Monitor step.
    """
    result = PowerLogAvailabilityModel(_log(None), _context({"LOG_BITMASK": 1.0}, LOG_BITMASK_DOC)).check()

    assert not result.available
    assert result.reason == "Power monitor logging is disabled in LOG_BITMASK"
    (issue,) = result.issues
    assert issue.param_name == "LOG_BITMASK"
    assert issue.suggested_value == 1.0 + 512.0
    assert issue.config_step == BATTERY_MONITOR_STEP


def test_user_learns_why_powr_can_be_missing_with_logging_enabled() -> None:
    """
    Explain that only ChibiOS autopilots write POWR.

    GIVEN a log without POWR records but with LOG_BITMASK bit 9 set,
    WHEN the power availability check runs,
    THEN the reason says that SITL and Linux boards never log POWR.
    """
    result = PowerLogAvailabilityModel(_log(None), _context({"LOG_BITMASK": 512.0}, LOG_BITMASK_DOC)).check()

    assert not result.available
    assert result.reason == (
        "Power monitor telemetry not logged but logging enabled; "
        "only ChibiOS autopilots write POWR, SITL and Linux boards never log it"
    )
    assert [issue.message for issue in result.issues] == ["No POWR messages found"]


def test_user_sees_which_powr_field_is_missing() -> None:
    """
    Name a POWR field missing from the log schema.

    GIVEN POWR records without the VServo field,
    WHEN the power availability check runs,
    THEN the data has an availability issue naming VServo.
    """
    result = PowerLogAvailabilityModel(_log([5.0, 5.0], omit=("VServo",)), _context()).check()

    assert result.available
    assert [issue.message for issue in result.issues] == ["VServo field not present in this firmware's POWR schema"]


def test_unmeasured_rails_are_not_an_availability_problem() -> None:
    """
    Accept NaN voltages, which ArduPilot logs for rails the board does not measure.

    GIVEN POWR records whose Vcc and VServo are NaN,
    WHEN the power availability check runs,
    THEN there are no availability issues.
    """
    nan = float("nan")
    result = PowerLogAvailabilityModel(_log([nan, nan], VServo=[nan, nan]), _context()).check()

    assert result.available
    assert not result.issues


# ---------------------------------------------------------------------------
# Analysis: board voltage
# ---------------------------------------------------------------------------


def test_user_sees_the_lowest_board_voltage_of_a_healthy_flight() -> None:
    """
    Report the lowest armed board voltage when it stays above the configured minimum.

    GIVEN an armed flight with Vcc between 4.9 V and 5.1 V and BRD_VBUS_MIN 4.3 V,
    WHEN the power analysis runs,
    THEN one informational finding gives the lowest Vcc, its time and the linked parameter and step.
    """
    log = _log([5.1, 5.0, 4.9, 5.0])

    result = PowerLogAnalysis(log, _context({"BRD_VBUS_MIN": 4.3})).analyse()

    assert result.available
    assert result.name == "Power monitor Analysis"
    assert result.reason == "Board power analysis complete"
    assert result.related_step == BATTERY_MONITOR_STEP
    (outcome,) = result.outcomes
    assert outcome.message == "Lowest board voltage (Vcc) while armed: 4.90 V"
    assert outcome.severity == "informational"
    assert outcome.value == pytest.approx(4.9)
    assert outcome.timestamp_us == pytest.approx(0.2e6)
    assert outcome.param_name == "BRD_VBUS_MIN"
    assert outcome.suggested_value is None
    assert outcome.related_step == BATTERY_MONITOR_STEP


def test_user_sees_board_voltage_dips_below_the_configured_arming_minimum() -> None:
    """
    Warn when Vcc falls below the vehicle's own BRD_VBUS_MIN while armed.

    GIVEN an armed flight whose Vcc dips below BRD_VBUS_MIN 4.3 V twice (4.2 V, then 4.1 V and 4.25 V),
    WHEN the power analysis runs,
    THEN one warning spans the first to the last dip, gives the lowest value and the interval and sample counts,
    and links BRD_VBUS_MIN without suggesting a value.
    """
    log = _log([5.0, 4.2, 5.0, 5.0, 4.1, 4.25, 5.0])

    (outcome,) = PowerLogAnalysis(log, _context({"BRD_VBUS_MIN": 4.3})).analyse().outcomes

    assert outcome.message == (
        "Board voltage (Vcc) fell below BRD_VBUS_MIN (4.30 V), the vehicle's configured arming minimum, "
        "while armed: lowest 4.10 V, in 2 interval(s) and 3 sample(s)"
    )
    assert outcome.severity == "warning"
    assert outcome.value == pytest.approx(4.1)
    assert outcome.timestamp_us == pytest.approx(0.1e6)
    assert outcome.end_timestamp_us == pytest.approx(0.5e6)
    assert outcome.param_name == "BRD_VBUS_MIN"
    assert outcome.suggested_value is None
    assert outcome.related_step == BATTERY_MONITOR_STEP
    assert outcome.evidence == {"BRD_VBUS_MIN": pytest.approx(4.3), "intervals": 2.0, "samples": 3.0}


def test_a_dip_while_disarmed_is_ignored() -> None:
    """
    Restrict the voltage check to armed time.

    GIVEN Vcc below BRD_VBUS_MIN only after the vehicle disarmed at 0.25 s,
    WHEN the power analysis runs,
    THEN there is no dip warning, only the armed minimum.
    """
    log = _log([5.0, 5.0, 5.0, 4.0, 4.0], arm=((0.0, 1.0), (0.25, 0.0)))

    assert _messages(log, {"BRD_VBUS_MIN": 4.3}) == ["Lowest board voltage (Vcc) while armed: 5.00 V"]


def test_a_dip_just_before_the_log_ends_while_armed_is_reported() -> None:
    """
    Keep the samples after the last ARM row when the log ends armed, as it does after a brownout.

    GIVEN a vehicle armed at 0 s with no later ARM row, and a Vcc dip in the last POWR sample,
    WHEN the power analysis runs,
    THEN the dip is reported.
    """
    log = _log([5.0, 5.0, 5.0, 3.9])

    (outcome,) = PowerLogAnalysis(log, _context({"BRD_VBUS_MIN": 4.3})).analyse().outcomes

    assert outcome.severity == "warning"
    assert outcome.value == pytest.approx(3.9)
    assert outcome.timestamp_us == pytest.approx(0.3e6)


def test_a_log_that_starts_armed_is_analysed_up_to_the_disarm() -> None:
    """
    Treat samples before a first ARM row that is a disarm as armed.

    GIVEN a log whose only ARM row is a disarm at 0.25 s, and a Vcc dip at 0.1 s,
    WHEN the power analysis runs,
    THEN the dip is reported.
    """
    log = _log([5.0, 4.0, 5.0, 4.0], arm=((0.25, 0.0),))

    (outcome,) = PowerLogAnalysis(log, _context({"BRD_VBUS_MIN": 4.3})).analyse().outcomes

    assert outcome.value == pytest.approx(4.0)
    assert outcome.timestamp_us == pytest.approx(0.1e6)
    assert outcome.end_timestamp_us == pytest.approx(0.1e6)


def test_user_is_told_when_no_arming_minimum_is_logged() -> None:
    """
    Do not invent a threshold when BRD_VBUS_MIN is not in the log.

    GIVEN a Vcc dip to 4.0 V and no BRD_VBUS_MIN parameter,
    WHEN the power analysis runs,
    THEN there is no warning, only the minimum and a note that no threshold was available.
    """
    log = _log([5.0, 4.0, 5.0])

    outcomes = PowerLogAnalysis(log, _context()).analyse().outcomes

    assert [outcome.message for outcome in outcomes] == [
        "Lowest board voltage (Vcc) while armed: 4.00 V",
        "BRD_VBUS_MIN is not in this log, so board voltage was not compared with an arming minimum",
    ]
    assert {outcome.severity for outcome in outcomes} == {"informational"}
    assert outcomes[0].param_name is None


@pytest.mark.parametrize("include_disarmed_sample", [False, True])
def test_user_is_told_when_the_arming_minimum_is_first_logged_after_disarming(include_disarmed_sample: bool) -> None:
    """
    Explain why readings could not be compared even though the parameter appears in the log.

    GIVEN BRD_VBUS_MIN first appears after disarming, with or without a later POWR sample,
    WHEN the power report is generated,
    THEN it shows the lowest armed voltage and explains why no armed samples were compared.
    """
    vcc = [5.0, 4.0, 3.0] if include_disarmed_sample else [5.0, 4.0]
    log = _log(vcc, arm=((0.0, 1.0), (0.15, 0.0)))
    log.parameter_history = ParameterHistory(changes={"BRD_VBUS_MIN": (ParameterChange(0.18, 4.3),)})

    assert _messages(log) == [
        "Lowest board voltage (Vcc) while armed: 4.00 V",
        (
            "Board voltage (Vcc) could not be compared with the arming minimum for 2 of 2 armed readings "
            "because no BRD_VBUS_MIN value was known at those times"
        ),
    ]


def test_user_sees_skipped_readings_and_voltage_dips_when_the_arming_minimum_is_first_logged_while_armed() -> None:
    """
    Warn about dips only where the arming minimum is known.

    GIVEN BRD_VBUS_MIN first appears between two low armed Vcc readings,
    WHEN the power report is generated,
    THEN only the later reading is flagged as a dip and the report explains why the earlier one was skipped.
    """
    log = _log([3.9, 4.0, 5.0])
    log.parameter_history = ParameterHistory(changes={"BRD_VBUS_MIN": (ParameterChange(0.05, 4.3),)})

    dip, note = PowerLogAnalysis(log, _context()).analyse().outcomes

    assert dip.severity == "warning"
    assert dip.value == pytest.approx(4.0)
    assert dip.evidence == {"BRD_VBUS_MIN": pytest.approx(4.3), "intervals": 1.0, "samples": 1.0}
    assert note.severity == "informational"
    assert note.message == (
        "Board voltage (Vcc) could not be compared with the arming minimum for 1 of 3 armed readings "
        "because no BRD_VBUS_MIN value was known at those times"
    )


def test_user_is_told_when_the_board_voltage_arming_minimum_is_disabled() -> None:
    """
    Treat BRD_VBUS_MIN 0 as the disabled minimum that ArduPilot documents.

    GIVEN a Vcc dip to 4.0 V and BRD_VBUS_MIN 0,
    WHEN the power analysis runs,
    THEN there is no warning, and a note links BRD_VBUS_MIN and says the minimum is disabled.
    """
    outcomes = PowerLogAnalysis(_log([5.0, 4.0, 5.0]), _context({"BRD_VBUS_MIN": 0.0})).analyse().outcomes

    assert [outcome.message for outcome in outcomes] == [
        "Lowest board voltage (Vcc) while armed: 4.00 V",
        "BRD_VBUS_MIN is 0, which disables the board voltage arming minimum, so Vcc was not compared with a minimum",
    ]
    assert outcomes[1].param_name == "BRD_VBUS_MIN"
    assert outcomes[1].severity == "informational"


def test_each_sample_is_compared_with_the_minimum_in_force_at_its_time() -> None:
    """
    Use the BRD_VBUS_MIN value the log had at each sample, not its final value.

    GIVEN BRD_VBUS_MIN raised from 4.3 V to 4.6 V at 0.25 s, and Vcc at 4.5 V before and after the change,
    WHEN the power analysis runs,
    THEN only the sample after the change is a dip, and a note says when the minimum changed while armed.
    """
    log = _log([5.0, 4.5, 5.0, 4.5, 5.0])

    dip, change = PowerLogAnalysis(log, _history_context("BRD_VBUS_MIN", 4.3, 0.25, 4.6)).analyse().outcomes

    assert dip.message == (
        "Board voltage (Vcc) fell below BRD_VBUS_MIN (4.60 V), the vehicle's configured arming minimum, "
        "while armed: lowest 4.50 V, in 1 interval(s) and 1 sample(s)"
    )
    assert dip.timestamp_us == pytest.approx(0.3e6)
    assert dip.evidence == {"BRD_VBUS_MIN": pytest.approx(4.6), "intervals": 1.0, "samples": 1.0}
    assert change.message == (
        "BRD_VBUS_MIN changed while armed, from 4.3 to 4.6; comparisons used the value in force at the time of each reading"
    )
    assert change.timestamp_us == pytest.approx(0.25e6)
    assert change.severity == "informational"


def test_the_reported_minimum_is_the_one_in_force_at_the_lowest_dip() -> None:
    """
    Quote the minimum that applied to the lowest sample when the minimum changed between dips.

    GIVEN BRD_VBUS_MIN 4.3 V until 0.25 s and 4.8 V after, with Vcc at 4.0 V before and 4.5 V after the change,
    WHEN the power analysis runs,
    THEN one warning covers both dips and quotes 4.3 V, the minimum in force at the 4.0 V sample.
    """
    log = _log([5.0, 4.0, 5.0, 4.5, 5.0])

    dip, _change = PowerLogAnalysis(log, _history_context("BRD_VBUS_MIN", 4.3, 0.25, 4.8)).analyse().outcomes

    assert dip.value == pytest.approx(4.0)
    assert dip.evidence == {"BRD_VBUS_MIN": pytest.approx(4.3), "intervals": 2.0, "samples": 2.0}
    assert dip.message.startswith("Board voltage (Vcc) fell below BRD_VBUS_MIN (4.30 V)")


def test_the_log_parameter_history_is_used_when_the_context_has_none() -> None:
    """
    Read the minimum from the log's own parameter history when the analysis context carries none.

    GIVEN a log whose parameter history sets BRD_VBUS_MIN 4.6 V, a context without parameters, and Vcc dipping to 4.5 V,
    WHEN the power analysis runs,
    THEN the dip below 4.6 V is reported.
    """
    log = _log([5.0, 4.5, 5.0])
    log.parameter_history = ParameterHistory(initial_values={"BRD_VBUS_MIN": 4.6})

    (outcome,) = PowerLogAnalysis(log, _context()).analyse().outcomes

    assert outcome.severity == "warning"
    assert outcome.evidence == {"BRD_VBUS_MIN": pytest.approx(4.6), "intervals": 1.0, "samples": 1.0}


def test_user_is_told_when_the_board_does_not_measure_its_voltage() -> None:
    """
    Report a Vcc logged as NaN throughout as not measured, not as bad data.

    GIVEN armed POWR records whose Vcc is NaN in every sample,
    WHEN the power analysis runs,
    THEN one informational finding says the autopilot does not measure board voltage.
    """
    nan = float("nan")

    outcomes = PowerLogAnalysis(_log([nan, nan, nan]), _context({"BRD_VBUS_MIN": 4.3})).analyse().outcomes

    assert [(outcome.message, outcome.severity) for outcome in outcomes] == [
        ("Board voltage (Vcc) is not measured on this autopilot", "informational")
    ]


def test_user_is_told_when_older_firmware_logs_zero_for_an_unmeasured_board_voltage() -> None:
    """
    Report a Vcc logged as 0 V throughout as not measured, as firmware before 4.4 does for an unmeasured rail.

    GIVEN armed POWR records whose Vcc is 0 V in every sample and no BRD_VBUS_MIN,
    WHEN the power analysis runs,
    THEN one informational finding says the autopilot does not measure board voltage, not a lowest value of 0 V.
    """
    outcomes = PowerLogAnalysis(_log([0.0, 0.0, 0.0]), _context()).analyse().outcomes

    assert [(outcome.message, outcome.severity) for outcome in outcomes] == [
        ("Board voltage (Vcc) is not measured on this autopilot", "informational")
    ]


def test_non_finite_samples_are_skipped_but_the_rest_is_analysed() -> None:
    """
    Ignore individual non-finite Vcc samples.

    GIVEN armed Vcc samples with a NaN and an infinity among valid values, one of them below BRD_VBUS_MIN,
    WHEN the power analysis runs,
    THEN the dip is found from the finite samples only.
    """
    log = _log([5.0, float("nan"), 4.2, float("inf"), 5.0])

    (outcome,) = PowerLogAnalysis(log, _context({"BRD_VBUS_MIN": 4.3})).analyse().outcomes

    assert outcome.value == pytest.approx(4.2)
    assert outcome.evidence == {"BRD_VBUS_MIN": pytest.approx(4.3), "intervals": 1.0, "samples": 1.0}


def test_the_lowest_board_voltage_ignores_non_finite_samples() -> None:
    """
    Report a finite lowest Vcc when some samples are NaN.

    GIVEN armed Vcc samples of 5.0 V and 4.9 V with a NaN between them, and no dip below BRD_VBUS_MIN,
    WHEN the power analysis runs,
    THEN the lowest board voltage is 4.90 V.
    """
    log = _log([5.0, float("nan"), 4.9])

    assert _messages(log, {"BRD_VBUS_MIN": 4.3}) == ["Lowest board voltage (Vcc) while armed: 4.90 V"]


# ---------------------------------------------------------------------------
# Analysis: servo rail
# ---------------------------------------------------------------------------


def test_servo_rail_is_only_checked_when_its_arming_minimum_is_enabled() -> None:
    """
    Skip VServo when BRD_VSERVO_MIN is 0 (the default, check disabled).

    GIVEN VServo at 0 V, which is normal on a board that does not power or sense the servo rail, and BRD_VSERVO_MIN 0,
    WHEN the power analysis runs,
    THEN no servo rail finding is made.
    """
    log = _log([5.0, 5.0], VServo=[0.0, 0.0])

    assert _messages(log, {"BRD_VBUS_MIN": 4.3, "BRD_VSERVO_MIN": 0.0}) == ["Lowest board voltage (Vcc) while armed: 5.00 V"]


def test_user_sees_servo_rail_dips_below_its_configured_arming_minimum() -> None:
    """
    Warn when VServo falls below an enabled BRD_VSERVO_MIN while armed.

    GIVEN BRD_VSERVO_MIN 4.8 V and VServo dipping to 4.5 V while armed,
    WHEN the power analysis runs,
    THEN a warning links BRD_VSERVO_MIN.
    """
    log = _log([5.0, 5.0, 5.0], VServo=[5.2, 4.5, 5.2])

    outcomes = PowerLogAnalysis(log, _context({"BRD_VBUS_MIN": 4.3, "BRD_VSERVO_MIN": 4.8})).analyse().outcomes

    servo = outcomes[-1]
    assert servo.message == (
        "Servo rail voltage (VServo) fell below BRD_VSERVO_MIN (4.80 V), the vehicle's configured arming minimum, "
        "while armed: lowest 4.50 V, in 1 interval(s) and 1 sample(s)"
    )
    assert servo.severity == "warning"
    assert servo.param_name == "BRD_VSERVO_MIN"
    assert servo.timestamp_us == pytest.approx(0.1e6)


def test_servo_rail_dips_count_only_while_its_minimum_is_enabled() -> None:
    """
    Check VServo only from the time BRD_VSERVO_MIN was enabled.

    GIVEN BRD_VSERVO_MIN changed from 0 (disabled) to 4.8 V at 0.15 s, and VServo at 4.5 V before and after,
    WHEN the power analysis runs,
    THEN only the dip after the change is reported, with a note about the change.
    """
    log = _log([5.0, 5.0, 5.0], VServo=[4.5, 5.2, 4.5])

    outcomes = PowerLogAnalysis(log, _history_context("BRD_VSERVO_MIN", 0.0, 0.15, 4.8)).analyse().outcomes

    dip, change = (outcome for outcome in outcomes if outcome.param_name == "BRD_VSERVO_MIN")
    assert dip.severity == "warning"
    assert dip.timestamp_us == pytest.approx(0.2e6)
    assert dip.evidence == {"BRD_VSERVO_MIN": pytest.approx(4.8), "intervals": 1.0, "samples": 1.0}
    assert change.severity == "informational"
    assert change.message.startswith("BRD_VSERVO_MIN changed while armed, from 0 to 4.8")


def test_the_lowest_servo_rail_voltage_ignores_samples_while_its_minimum_was_disabled() -> None:
    """
    Report the lowest VServo only from samples taken while BRD_VSERVO_MIN was enabled.

    GIVEN BRD_VSERVO_MIN changed from 0 (disabled) to 4.8 V at 0.15 s, and VServo at 1.0 V before and 5.1 V after,
    WHEN the power analysis runs,
    THEN the lowest servo rail voltage is 5.10 V, not the 1.0 V from before the check was enabled.
    """
    log = _log([5.0, 5.0, 5.0], VServo=[1.0, 5.2, 5.1])

    outcomes = PowerLogAnalysis(log, _history_context("BRD_VSERVO_MIN", 0.0, 0.15, 4.8)).analyse().outcomes

    lowest, _change = (outcome for outcome in outcomes if outcome.param_name == "BRD_VSERVO_MIN")
    assert lowest.message == "Lowest servo rail voltage (VServo) while armed: 5.10 V"
    assert lowest.timestamp_us == pytest.approx(0.2e6)


def test_a_minimum_changed_on_the_ground_between_flights_is_not_called_an_armed_change() -> None:
    """
    Word a minimum edited between two flights as a change between armed periods.

    GIVEN a vehicle armed until 0.15 s and again from 0.25 s, with BRD_VBUS_MIN changed from 4.3 V to 4.6 V at 0.2 s,
    WHEN the power analysis runs,
    THEN the note says the minimum changed between armed periods, at the time of the edit.
    """
    log = _log([5.0, 5.0, 5.0, 5.0, 5.0], arm=((0.0, 1.0), (0.15, 0.0), (0.25, 1.0)))

    _lowest, change = PowerLogAnalysis(log, _history_context("BRD_VBUS_MIN", 4.3, 0.2, 4.6)).analyse().outcomes

    assert change.message == (
        "BRD_VBUS_MIN changed between armed periods, from 4.3 to 4.6; "
        "comparisons used the value in force at the time of each reading"
    )
    assert change.timestamp_us == pytest.approx(0.2e6)


# Two flights with no POWR rows between them. The vehicle disarms at 1 s and re-arms at 4 s.
TWO_FLIGHTS_TIME_US = [0.0, 0.1, 5.0, 5.1]
TWO_FLIGHTS_ARM = ((0.0, 1.0), (1.0, 0.0), (4.0, 1.0))


def test_a_ground_edit_between_flights_without_disarmed_rows_is_not_called_an_armed_change() -> None:
    """
    Date a minimum's change by its parameter record, not by the POWR rows around it.

    GIVEN two flights with no POWR rows while disarmed, and BRD_VBUS_MIN changed on the ground at 2 s,
    WHEN the power analysis runs,
    THEN the note says the minimum changed between armed periods, at 2 s.
    """
    log = _log([5.0, 5.0, 5.0, 5.0], TimeUS=TWO_FLIGHTS_TIME_US, arm=TWO_FLIGHTS_ARM)

    _lowest, change = PowerLogAnalysis(log, _history_context("BRD_VBUS_MIN", 4.3, 2.0, 4.6)).analyse().outcomes

    assert change.message.startswith("BRD_VBUS_MIN changed between armed periods, from 4.3 to 4.6")
    assert change.timestamp_us == pytest.approx(2.0e6)


@pytest.mark.parametrize("final_minimum", [4.6, 4.3], ids=["new-minimum", "reverted-minimum"])
def test_each_minimum_edit_between_samples_has_its_own_note(final_minimum: float) -> None:
    """
    Report every minimum edit with its own time and armed state.

    GIVEN two flights with no POWR rows between them and minimum edits on the ground and just after re-arming,
    WHEN the power analysis runs,
    THEN both edits are reported even when the second restores the original minimum.
    """
    log = _log([5.0, 5.0, 5.0, 5.0], TimeUS=TWO_FLIGHTS_TIME_US, arm=TWO_FLIGHTS_ARM)
    history = ParameterHistory(
        initial_values={"BRD_VBUS_MIN": 4.3},
        changes={"BRD_VBUS_MIN": (ParameterChange(2.0, 4.5), ParameterChange(4.1, final_minimum))},
    )
    context = LogAnalysisContext(
        parameters=history.latest_values, configuration_steps=STEPS, apm_doc=None, parameter_history=history
    )

    _lowest, ground_edit, armed_edit = PowerLogAnalysis(log, context).analyse().outcomes

    assert ground_edit.message.startswith("BRD_VBUS_MIN changed between armed periods, from 4.3 to 4.5;")
    assert ground_edit.timestamp_us == pytest.approx(2.0e6)
    assert ground_edit.value == pytest.approx(4.5)
    assert armed_edit.message.startswith(f"BRD_VBUS_MIN changed while armed, from 4.5 to {final_minimum:g};")
    assert armed_edit.timestamp_us == pytest.approx(4.1e6)
    assert armed_edit.value == pytest.approx(final_minimum)


def test_an_edit_just_before_disarming_is_an_armed_change() -> None:
    """
    Call a change made in flight after the last POWR row of that flight a change while armed.

    GIVEN two flights with no POWR rows while disarmed, and BRD_VBUS_MIN changed at 0.95 s, before the disarm at 1 s,
    WHEN the power analysis runs,
    THEN the note says the minimum changed while armed.
    """
    log = _log([5.0, 5.0, 5.0, 5.0], TimeUS=TWO_FLIGHTS_TIME_US, arm=TWO_FLIGHTS_ARM)

    _lowest, change = PowerLogAnalysis(log, _history_context("BRD_VBUS_MIN", 4.3, 0.95, 4.6)).analyse().outcomes

    assert change.message.startswith("BRD_VBUS_MIN changed while armed, from 4.3 to 4.6")
    assert change.timestamp_us == pytest.approx(0.95e6)


def test_without_arm_data_a_change_is_worded_neutrally() -> None:
    """
    Do not claim armed or disarmed for a change when only the POWR Safety field gives armed time.

    GIVEN a log without ARM rows, armed per the Safety field, and BRD_VBUS_MIN changed at 0.15 s,
    WHEN the power analysis runs,
    THEN the note says the minimum changed during the log.
    """
    log = _log([5.0, 5.0, 5.0], Safety=[SAFETY_SWITCH_ARMED_VEHICLE_ARMED] * 3, arm=None)

    _lowest, change = PowerLogAnalysis(log, _history_context("BRD_VBUS_MIN", 4.3, 0.15, 4.6)).analyse().outcomes

    assert change.message.startswith("BRD_VBUS_MIN changed during the log, from 4.3 to 4.6")


def test_dips_in_two_flights_are_two_intervals_even_without_rows_between_them() -> None:
    """
    Count dips in separate flights as separate intervals when the log has no POWR rows between the flights.

    GIVEN two flights with no POWR rows while disarmed, and Vcc below BRD_VBUS_MIN at the end of the first
    and the start of the second,
    WHEN the power analysis runs,
    THEN the warning counts 2 intervals and 2 samples.
    """
    log = _log([5.0, 4.0, 4.0, 5.0], TimeUS=TWO_FLIGHTS_TIME_US, arm=TWO_FLIGHTS_ARM)

    (outcome,) = PowerLogAnalysis(log, _context({"BRD_VBUS_MIN": 4.3})).analyse().outcomes

    assert outcome.evidence == {"BRD_VBUS_MIN": pytest.approx(4.3), "intervals": 2.0, "samples": 2.0}


def test_a_servo_rail_without_readings_while_its_minimum_was_enabled_has_no_finding() -> None:
    """
    Make no servo rail finding when VServo has no finite sample while its minimum is enabled.

    GIVEN BRD_VSERVO_MIN changed from 0 to 4.8 V at 0.05 s, and VServo read 5.0 V before and NaN after,
    WHEN the power analysis runs,
    THEN there is no servo rail finding.
    """
    log = _log([5.0, 5.0], VServo=[5.0, float("nan")])

    outcomes = PowerLogAnalysis(log, _history_context("BRD_VSERVO_MIN", 0.0, 0.05, 4.8)).analyse().outcomes

    assert [outcome for outcome in outcomes if outcome.param_name == "BRD_VSERVO_MIN"] == []


def test_a_servo_rail_minimum_enabled_only_after_disarming_is_not_checked() -> None:
    """
    Skip VServo when BRD_VSERVO_MIN was enabled only after the vehicle disarmed.

    GIVEN a vehicle disarmed at 0.15 s, and BRD_VSERVO_MIN changed from 0 to 4.8 V at 0.25 s,
    WHEN the power analysis runs,
    THEN there is no servo rail finding.
    """
    log = _log([5.0, 5.0, 5.0, 5.0], VServo=[4.5, 4.5, 4.5, 4.5], arm=((0.0, 1.0), (0.15, 0.0)))

    outcomes = PowerLogAnalysis(log, _history_context("BRD_VSERVO_MIN", 0.0, 0.25, 4.8)).analyse().outcomes

    assert [outcome for outcome in outcomes if outcome.param_name == "BRD_VSERVO_MIN"] == []


def test_user_is_told_when_an_enabled_servo_rail_check_has_no_measurement() -> None:
    """
    Point out that BRD_VSERVO_MIN cannot be checked on a board that does not measure the servo rail.

    GIVEN BRD_VSERVO_MIN 4.8 V and VServo logged as NaN,
    WHEN the power analysis runs,
    THEN an informational finding says the servo rail is not measured.
    """
    nan = float("nan")
    log = _log([5.0, 5.0], VServo=[nan, nan])

    outcomes = PowerLogAnalysis(log, _context({"BRD_VBUS_MIN": 4.3, "BRD_VSERVO_MIN": 4.8})).analyse().outcomes

    assert outcomes[-1].message == "Servo rail voltage (VServo) is not measured on this autopilot"
    assert outcomes[-1].param_name == "BRD_VSERVO_MIN"
    assert outcomes[-1].severity == "informational"


# ---------------------------------------------------------------------------
# Analysis: scope and availability of the result
# ---------------------------------------------------------------------------


def test_missing_powr_makes_the_analysis_unavailable() -> None:
    """
    Report no analysis without POWR data.

    GIVEN a log without POWR records,
    WHEN the power analysis runs,
    THEN it is unavailable without findings.
    """
    result = PowerLogAnalysis(_log(None), _context()).analyse()

    assert not result.available
    assert not result.outcomes
    assert result.reason == "No POWR data available for analysis"


def test_without_arm_or_safety_data_the_armed_time_is_unknown() -> None:
    """
    Make no "while armed" finding when neither an ARM message nor the POWR Safety field gives armed time.

    GIVEN POWR records with a dip, no Safety field and no ARM message,
    WHEN the power analysis runs,
    THEN the analysis is unavailable and says that the armed time is unknown.
    """
    result = PowerLogAnalysis(_log([5.0, 4.0, 5.0], arm=None), _context({"BRD_VBUS_MIN": 4.3})).analyse()

    assert not result.available
    assert not result.outcomes
    assert result.reason == "No ARM message and no POWR Safety field, so the armed time is unknown"


def test_without_arm_data_the_safety_armed_bit_limits_the_analysis_to_armed_time() -> None:
    """
    Take armed time from the POWR Safety field when the log has no ARM message.

    GIVEN a bench log without ARM rows where the vehicle is armed for the first two samples only (Safety bit 2),
    and Vcc dips after disarming,
    WHEN the power analysis runs,
    THEN only the armed samples are analysed and the reason says where armed time came from.
    """
    safety = [SAFETY_SWITCH_ARMED_VEHICLE_ARMED] * 2 + [SAFETY_SWITCH_ARMED] * 2
    log = _log([5.0, 5.0, 4.0, 4.0], Safety=safety, arm=None)

    result = PowerLogAnalysis(log, _context({"BRD_VBUS_MIN": 4.3})).analyse()

    assert result.reason == "Board power analysis complete; No ARM message; armed time taken from the POWR Safety field"
    assert [outcome.message for outcome in result.outcomes] == ["Lowest board voltage (Vcc) while armed: 5.00 V"]


def test_a_bench_log_that_never_armed_has_nothing_to_analyse() -> None:
    """
    Make no "while armed" finding for a vehicle that never armed.

    GIVEN a log without ARM rows whose Safety field never has the armed bit, and a Vcc dip,
    WHEN the power analysis runs,
    THEN the analysis is unavailable because there are no armed samples.
    """
    log = _log([5.0, 4.0], Safety=[SAFETY_SWITCH_ARMED] * 2, arm=None)

    result = PowerLogAnalysis(log, _context({"BRD_VBUS_MIN": 4.3})).analyse()

    assert not result.available
    assert result.reason == "No armed POWR samples"


def test_powr_logged_only_while_disarmed_has_nothing_to_analyse() -> None:
    """
    Report no analysis when no POWR sample is armed.

    GIVEN POWR records that all fall after the vehicle disarmed,
    WHEN the power analysis runs,
    THEN it is unavailable and says there were no armed samples.
    """
    log = _log([5.0, 4.0], TimeUS=[10.0, 10.1], arm=((0.0, 1.0), (5.0, 0.0)))

    result = PowerLogAnalysis(log, _context({"BRD_VBUS_MIN": 4.3})).analyse()

    assert not result.available
    assert result.reason == "No armed POWR samples"


# ---------------------------------------------------------------------------
# Registration and configuration step lookup
# ---------------------------------------------------------------------------


def test_power_analysis_is_registered_and_runs_in_the_log_report() -> None:
    """
    Show board power findings in the log analysis report.

    GIVEN a log with a Vcc dip below BRD_VBUS_MIN,
    WHEN the full log analysis runs,
    THEN the power subsystem uses the power models, shows the flight controller and battery monitor hardware,
    and reports the dip.
    """
    spec = next(spec for spec in LOG_ANALYSIS_SUBSYSTEMS if spec.key == "power")
    assert spec.availability_model is PowerLogAvailabilityModel
    assert spec.analysis_model is PowerLogAnalysis
    assert spec.component_keys == ("Flight Controller", "Battery Monitor")

    summary = analyze_log(_log([5.0, 4.0, 5.0]), _context({"BRD_VBUS_MIN": 4.3}))

    availability, analysis = next(
        pair for pair in summary.paired_availability_and_analysis_results() if pair[0].subsystem_key == "power"
    )
    assert availability.available
    assert analysis is not None
    assert [outcome.severity for outcome in analysis.outcomes] == ["warning"]


@pytest.mark.parametrize(
    ("vehicle", "battery_monitor_step"),
    [
        ("ArduCopter", "09_battery_monitor.param"),
        ("ArduPlane", "09_battery_monitor.param"),
        ("Rover", "12_battery_monitor.param"),
        ("Heli", "16_battery_monitor.param"),
    ],
)
def test_the_battery_monitor_step_is_found_in_the_shipped_configuration_steps(vehicle: str, battery_monitor_step: str) -> None:
    """
    Resolve the step from each vehicle's real configuration steps, some of which document POWR twice.

    GIVEN the configuration steps shipped with the application for a vehicle type,
    WHEN the power availability check runs,
    THEN it links that vehicle's Battery Monitor step.
    """
    steps_file = Path(__file__).parents[2] / "ardupilot_methodic_configurator" / f"configuration_steps_{vehicle}.json"
    steps = json.loads(steps_file.read_text(encoding="utf-8"))["steps"]
    context = LogAnalysisContext(parameters={}, configuration_steps=steps, apm_doc=None)

    result = PowerLogAvailabilityModel(_log([5.0, 5.0]), context).check()

    assert result.related_step == battery_monitor_step
