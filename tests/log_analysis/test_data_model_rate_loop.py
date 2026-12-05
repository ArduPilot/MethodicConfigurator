#!/usr/bin/env python3

"""
Tests for the rate-loop availability and analysis models.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2026 L-X-Yao <46416489+L-X-Yao@users.noreply.github.com>

SPDX-License-Identifier: GPL-3.0-or-later
"""

from unittest.mock import MagicMock

import numpy as np
import pytest

from ardupilot_methodic_configurator.log_analysis.data_model_log_analysis import LOG_ANALYSIS_SUBSYSTEMS
from ardupilot_methodic_configurator.log_analysis.data_model_log_analysis_context import LogAnalysisContext
from ardupilot_methodic_configurator.log_analysis.data_model_rate_loop import (
    RateLoopLogAnalysis,
    RateLoopLogAvailabilityModel,
)

# pylint: disable=duplicate-code  # shares the LogData mock helper shape with the VIBE tests


def _context(parameters: dict[str, float] | None = None) -> LogAnalysisContext:
    return LogAnalysisContext(
        parameters=parameters or {},
        configuration_steps={},
        vehicle_components={},
        apm_doc=None,
    )


def _rate_records(
    values: dict[str, np.ndarray],
    fields: tuple[str, ...],
    n: int = 100,
) -> np.ndarray:
    data = {
        "TimeUS": np.linspace(0.0, 10.0, n),
        "ROut": np.full(n, 0.05),
        "POut": np.full(n, 0.05),
        "YOut": np.full(n, 0.05),
        "RDes": np.full(n, 1.0),
        "PDes": np.full(n, 1.0),
        "YDes": np.full(n, 1.0),
    }
    data.update(values)
    return np.array(
        [tuple(float(data[field][i]) for field in fields) for i in range(n)],
        dtype=[(field, "f8") for field in fields],
    )


def _log_data(
    rate: np.ndarray | None,
    arm: np.ndarray | None = None,
    events: np.ndarray | None = None,
    throttle: np.ndarray | None = None,
) -> MagicMock:
    log_data = MagicMock()
    messages = {"RATE": rate, "ARM": arm, "EV": events, "CTUN": throttle}

    def get_columns(name: str) -> np.ndarray | None:
        return messages.get(name)

    def get_field(name: str, field: str, **_kwargs) -> np.ndarray:
        records = messages.get(name)
        if records is None:
            raise KeyError(name)
        return records[field]

    log_data.get_message_columns.side_effect = get_columns
    log_data.get_field.side_effect = get_field
    return log_data


def _arm_records(states: list[int], times: list[float]) -> np.ndarray:
    return np.array(
        list(zip(states, times, strict=True)),
        dtype=[("ArmState", "f8"), ("TimeUS", "f8")],
    )


def _ev_records(event_ids: list[int], times: list[float]) -> np.ndarray:
    return np.array(
        list(zip(times, event_ids, strict=True)),
        dtype=[("TimeUS", "f8"), ("Id", "f8")],
    )


def _throttle_records(throttle: np.ndarray, times: np.ndarray) -> np.ndarray:
    return np.array(
        list(zip(times, throttle, strict=True)),
        dtype=[("TimeUS", "f8"), ("ThO", "f8")],
    )


class TestRateLoopAvailability:
    """Tests for RateLoopLogAvailabilityModel."""

    def test_missing_rate_is_unavailable(self) -> None:
        model = RateLoopLogAvailabilityModel(_log_data(None), _context())
        result = model.check()
        assert result.available is False
        assert "RATE" in result.reason

    def test_all_fields_present_is_available(self) -> None:
        rate = _rate_records({}, ("TimeUS", "ROut", "POut", "YOut", "RDes", "PDes", "YDes"))
        model = RateLoopLogAvailabilityModel(_log_data(rate), _context())
        result = model.check()
        assert result.available is True
        assert not result.issues

    def test_missing_field_reports_an_issue(self) -> None:
        rate = _rate_records({}, ("TimeUS", "ROut", "POut", "RDes", "PDes", "YDes"))
        model = RateLoopLogAvailabilityModel(_log_data(rate), _context())
        issues = model.check_fields_present("RATE", ("TimeUS", "ROut", "POut", "YOut", "RDes", "PDes", "YDes"))
        assert any("YOut" in issue.message for issue in issues)


class TestRateLoopAnalysis:
    """Tests for RateLoopLogAnalysis."""

    def test_missing_rate_is_unavailable(self) -> None:
        model = RateLoopLogAnalysis(_log_data(None), _context())
        result = model.analyse()
        assert result.available is False
        assert not result.outcomes

    def test_below_warning_is_available_with_no_outcomes(self) -> None:
        rate = _rate_records({"ROut": np.full(100, 0.099)}, ("TimeUS", "ROut", "POut", "YOut", "RDes", "PDes", "YDes"))
        model = RateLoopLogAnalysis(_log_data(rate), _context())
        result = model.analyse()
        assert result.available is True
        assert not result.outcomes

    @pytest.mark.parametrize(
        ("value", "severity"),
        [(0.10, "warning"), (0.149, "warning"), (0.15, "critical")],
    )
    def test_threshold_boundaries(self, value: float, severity: str) -> None:
        rate = _rate_records(
            {"ROut": np.full(100, value)},
            ("TimeUS", "ROut", "POut", "YOut", "RDes", "PDes", "YDes"),
        )
        model = RateLoopLogAnalysis(_log_data(rate), _context())
        result = model.analyse()
        assert result.available is True
        assert len(result.outcomes) == 1
        outcome = result.outcomes[0]
        assert outcome.severity == severity
        assert outcome.source == "METHODIC-PID"
        assert outcome.value == pytest.approx(value)
        assert "Roll" in outcome.message

    def test_arm_window_excludes_unarmed_samples(self) -> None:
        values = np.concatenate([np.full(50, 1.0), np.full(50, 0.05)])
        rate = _rate_records(
            {"ROut": values},
            ("TimeUS", "ROut", "POut", "YOut", "RDes", "PDes", "YDes"),
        )
        arm = _arm_records([0, 1], [0.0, 5.0])
        model = RateLoopLogAnalysis(_log_data(rate, arm), _context())
        result = model.analyse()
        assert result.available is True
        assert not result.outcomes  # the high samples are all before arming

    def test_no_arm_message_uses_all_samples(self) -> None:
        rate = _rate_records(
            {"ROut": np.full(100, 0.05)},
            ("TimeUS", "ROut", "POut", "YOut", "RDes", "PDes", "YDes"),
        )
        model = RateLoopLogAnalysis(_log_data(rate, None), _context())
        result = model.analyse()
        assert result.available is True
        assert "No ARM message" in result.reason

    def test_arm_without_an_armed_window_is_unavailable(self) -> None:
        rate = _rate_records({}, ("TimeUS", "ROut", "POut", "YOut", "RDes", "PDes", "YDes"))
        arm = _arm_records([0], [0.0])
        model = RateLoopLogAnalysis(_log_data(rate, arm), _context())
        result = model.analyse()
        assert result.available is False
        assert "no armed RATE samples" in result.reason

    def test_rate_loop_is_registered(self) -> None:
        keys = {spec.key for spec in LOG_ANALYSIS_SUBSYSTEMS}
        assert "rate_loop" in keys


class TestRateLoopEdges:
    """Partial axes, NaN samples, sample boundaries and arm shapes."""

    def test_missing_field_check_and_analyse_do_not_claim_all_axes(self) -> None:
        rate = _rate_records(
            {},
            ("TimeUS", "ROut", "POut", "RDes", "PDes", "YDes"),
        )
        log_data = _log_data(rate)
        availability = RateLoopLogAvailabilityModel(log_data, _context()).check()
        assert any("YOut" in issue.message for issue in availability.issues)

        result = RateLoopLogAnalysis(log_data, _context()).analyse()
        assert result.available is True
        assert not result.outcomes
        assert "not analysed: Yaw" in result.reason
        assert "all axes are within" not in result.reason

    def test_one_nan_sample_does_not_drop_the_whole_axis(self) -> None:
        values = np.full(100, 0.12)
        values[50] = np.nan
        rate = _rate_records(
            {"ROut": values},
            ("TimeUS", "ROut", "POut", "YOut", "RDes", "PDes", "YDes"),
        )
        result = RateLoopLogAnalysis(_log_data(rate), _context()).analyse()
        assert result.available is True
        assert len(result.outcomes) == 1
        assert result.outcomes[0].severity == "warning"

    def test_ten_samples_is_skipped(self) -> None:
        rate = _rate_records(
            {"ROut": np.full(10, 0.2)},
            ("TimeUS", "ROut", "POut", "YOut", "RDes", "PDes", "YDes"),
            n=10,
        )
        result = RateLoopLogAnalysis(_log_data(rate), _context()).analyse()
        assert result.available is False

    def test_eleven_samples_is_analyzed(self) -> None:
        rate = _rate_records(
            {"ROut": np.full(11, 0.2)},
            ("TimeUS", "ROut", "POut", "YOut", "RDes", "PDes", "YDes"),
            n=11,
        )
        result = RateLoopLogAnalysis(_log_data(rate), _context()).analyse()
        assert result.available is True
        assert len(result.outcomes) == 1

    def test_peak_and_timestamp_ignore_a_larger_peak_outside_arm(self) -> None:
        values = np.full(100, 0.12)
        values[50] = 0.2
        values[90] = 1.0
        rate = _rate_records(
            {"ROut": values},
            ("TimeUS", "ROut", "POut", "YOut", "RDes", "PDes", "YDes"),
        )
        arm = _arm_records([1, 0], [2.0, 8.0])
        result = RateLoopLogAnalysis(_log_data(rate, arm), _context()).analyse()
        assert result.available is True
        assert len(result.outcomes) == 1
        outcome = result.outcomes[0]
        time_seconds = rate["TimeUS"]
        inside = (time_seconds >= 2.0) & (time_seconds <= 8.0)
        expected_rms = float(np.sqrt(np.mean(values[inside] ** 2)))
        assert outcome.value == pytest.approx(expected_rms)
        assert outcome.timestamp_us == pytest.approx(float(time_seconds[50]) * 1e6)
        assert "peak 0.200" in outcome.message

    def test_log_ends_armed_uses_the_rate_tail(self) -> None:
        values = np.full(100, 0.05)
        values[60:] = 0.2
        rate = _rate_records(
            {"ROut": values},
            ("TimeUS", "ROut", "POut", "YOut", "RDes", "PDes", "YDes"),
        )
        arm = _arm_records([0, 1], [0.0, 5.0])
        result = RateLoopLogAnalysis(_log_data(rate, arm), _context()).analyse()
        assert result.available is True
        assert len(result.outcomes) == 1

    def test_log_starts_armed_when_the_first_event_is_disarm(self) -> None:
        values = np.full(100, 0.2)
        values[60:] = 0.05
        rate = _rate_records(
            {"ROut": values},
            ("TimeUS", "ROut", "POut", "YOut", "RDes", "PDes", "YDes"),
        )
        arm = _arm_records([0], [5.0])
        result = RateLoopLogAnalysis(_log_data(rate, arm), _context()).analyse()
        assert result.available is True
        assert len(result.outcomes) == 1

    def test_arm_window_outside_rate_samples_is_unavailable(self) -> None:
        rate = _rate_records({}, ("TimeUS", "ROut", "POut", "YOut", "RDes", "PDes", "YDes"))
        arm = _arm_records([1, 0], [20.0, 30.0])
        result = RateLoopLogAnalysis(_log_data(rate, arm), _context()).analyse()
        assert result.available is False
        assert "no armed RATE samples" in result.reason


class TestRateLoopFlightScope:
    """Only EV NOT_LANDED to LAND_COMPLETE samples are graded."""

    def test_ground_stick_movement_is_not_graded(self) -> None:
        times = np.linspace(0.0, 10.0, 100)
        yaw = np.full(100, 0.05)
        yaw[times < 2.0] = 1.0
        yaw[times > 8.0] = 1.0
        rate = _rate_records(
            {"YOut": yaw},
            ("TimeUS", "ROut", "POut", "YOut", "RDes", "PDes", "YDes"),
        )
        arm = _arm_records([1, 0], [0.5, 9.5])
        events = _ev_records([28, 18], [2.0, 8.0])
        result = RateLoopLogAnalysis(_log_data(rate, arm, events), _context()).analyse()
        assert result.available is True
        assert not result.outcomes

    def test_yaw_between_land_complete_maybe_and_land_complete_is_not_graded(self) -> None:
        times = np.linspace(0.0, 10.0, 100)
        yaw = np.full(100, 0.05)
        yaw[(times >= 7.0) & (times < 8.0)] = 1.0
        rate = _rate_records(
            {"YOut": yaw},
            ("TimeUS", "ROut", "POut", "YOut", "RDes", "PDes", "YDes"),
        )
        arm = _arm_records([1, 0], [0.5, 9.5])
        events = _ev_records([28, 17, 18], [2.0, 7.0, 8.0])
        result = RateLoopLogAnalysis(_log_data(rate, arm, events), _context()).analyse()
        assert result.available is True
        assert not result.outcomes

    def test_repeated_land_complete_maybe_does_not_end_the_flight_early(self) -> None:
        times = np.linspace(0.0, 10.0, 100)
        yaw = np.full(100, 0.05)
        yaw[(times >= 7.0) & (times < 8.0)] = 1.0  # between the two LAND_COMPLETE_MAYBE events
        yaw[(times >= 8.0) & (times < 9.0)] = 5.0  # disarm tail before the confirmed landing
        rate = _rate_records(
            {"YOut": yaw},
            ("TimeUS", "ROut", "POut", "YOut", "RDes", "PDes", "YDes"),
        )
        arm = _arm_records([1, 0], [0.5, 9.5])
        events = _ev_records([28, 17, 17, 18], [2.0, 7.0, 8.0, 9.0])
        result = RateLoopLogAnalysis(_log_data(rate, arm, events), _context()).analyse()
        assert result.available is True
        assert len(result.outcomes) == 1
        expected = float(np.sqrt(np.mean(yaw[(times >= 2.0) & (times < 8.0)] ** 2)))
        assert result.outcomes[0].value == pytest.approx(expected)

    def test_land_complete_maybe_without_confirmation_grades_to_the_log_end(self) -> None:
        times = np.linspace(0.0, 10.0, 100)
        yaw = np.full(100, 0.05)
        yaw[times >= 5.0] = 1.0
        rate = _rate_records(
            {"YOut": yaw},
            ("TimeUS", "ROut", "POut", "YOut", "RDes", "PDes", "YDes"),
        )
        arm = _arm_records([1], [0.5])
        events = _ev_records([28, 17], [2.0, 5.0])
        result = RateLoopLogAnalysis(_log_data(rate, arm, events), _context()).analyse()
        assert result.available is True
        assert len(result.outcomes) == 1
        expected = float(np.sqrt(np.mean(yaw[times >= 2.0] ** 2)))
        assert result.outcomes[0].value == pytest.approx(expected)

    def test_not_landed_after_a_candidate_restarts_the_window(self) -> None:
        times = np.linspace(0.0, 10.0, 100)
        yaw = np.full(100, 0.05)
        yaw[(times >= 2.0) & (times < 5.0)] = 0.2
        yaw[(times >= 5.0) & (times < 7.0)] = 5.0  # ground while the LAND_COMPLETE was not logged
        yaw[(times >= 7.0) & (times < 8.0)] = 0.25
        rate = _rate_records(
            {"YOut": yaw},
            ("TimeUS", "ROut", "POut", "YOut", "RDes", "PDes", "YDes"),
        )
        arm = _arm_records([1, 0], [0.5, 9.5])
        events = _ev_records([28, 17, 28, 17, 18], [2.0, 5.0, 7.0, 8.0, 9.0])
        result = RateLoopLogAnalysis(_log_data(rate, arm, events), _context()).analyse()
        assert result.available is True
        assert len(result.outcomes) == 1
        window = ((times >= 2.0) & (times < 5.0)) | ((times >= 7.0) & (times < 8.0))
        expected = float(np.sqrt(np.mean(yaw[window] ** 2)))
        assert result.outcomes[0].value == pytest.approx(expected)

    def test_trailing_land_complete_maybe_extends_the_window_to_the_confirmation(self) -> None:
        times = np.linspace(0.0, 10.0, 100)
        yaw = np.full(100, 0.05)
        yaw[(times >= 7.0) & (times < 9.0)] = 1.0
        yaw[times >= 9.0] = 5.0  # after the confirmed landing
        rate = _rate_records(
            {"YOut": yaw},
            ("TimeUS", "ROut", "POut", "YOut", "RDes", "PDes", "YDes"),
        )
        arm = _arm_records([1, 0], [0.5, 9.5])
        events = _ev_records([28, 17, 18, 17], [2.0, 7.0, 9.0, 9.001])
        result = RateLoopLogAnalysis(_log_data(rate, arm, events), _context()).analyse()
        assert result.available is True
        assert len(result.outcomes) == 1
        expected = float(np.sqrt(np.mean(yaw[(times >= 2.0) & (times < 9.0)] ** 2)))
        assert result.outcomes[0].value == pytest.approx(expected)

    def test_a_late_land_complete_maybe_does_not_prove_the_candidate_was_cleared(self) -> None:
        times = np.linspace(0.0, 25.0, 250)
        yaw = np.full(250, 0.05)
        yaw[(times >= 2.0) & (times < 7.0)] = 0.2
        yaw[(times >= 7.0) & (times < 9.0)] = 5.0  # landing tail, must stay outside the window
        rate = _rate_records(
            {"TimeUS": times, "YOut": yaw},
            ("TimeUS", "ROut", "POut", "YOut", "RDes", "PDes", "YDes"),
            n=250,
        )
        arm = _arm_records([1], [0.5])
        events = _ev_records([28, 17, 18, 17], [2.0, 7.0, 9.0, 20.0])
        result = RateLoopLogAnalysis(_log_data(rate, arm, events), _context()).analyse()
        assert result.available is True
        assert len(result.outcomes) == 1
        assert result.outcomes[0].value == pytest.approx(0.2)

    def test_zero_throttle_flight_samples_are_graded(self) -> None:
        times = np.linspace(0.0, 10.0, 100)
        yaw = np.full(100, 0.2)
        rate = _rate_records(
            {"YOut": yaw},
            ("TimeUS", "ROut", "POut", "YOut", "RDes", "PDes", "YDes"),
        )
        arm = _arm_records([1, 0], [0.5, 9.5])
        events = _ev_records([28, 18], [2.0, 8.0])
        throttle = _throttle_records(np.zeros(100), times)
        result = RateLoopLogAnalysis(_log_data(rate, arm, events, throttle), _context()).analyse()
        assert result.available is True
        assert len(result.outcomes) == 1
        assert result.outcomes[0].severity == "critical"

    def test_no_land_detector_events_grades_armed_samples_with_a_caveat(self) -> None:
        times = np.linspace(0.0, 10.0, 100)
        yaw = np.full(100, 0.05)
        yaw[times < 2.0] = 1.0
        rate = _rate_records(
            {"YOut": yaw},
            ("TimeUS", "ROut", "POut", "YOut", "RDes", "PDes", "YDes"),
        )
        arm = _arm_records([1, 0], [0.5, 9.5])
        result = RateLoopLogAnalysis(_log_data(rate, arm), _context()).analyse()
        assert result.available is True
        assert len(result.outcomes) == 1
        assert "No in-flight evidence" in result.reason

    def test_first_event_land_complete_means_the_log_starts_in_flight(self) -> None:
        times = np.linspace(0.0, 10.0, 100)
        yaw = np.full(100, 0.05)
        yaw[times >= 5.0] = 1.0
        rate = _rate_records(
            {"YOut": yaw},
            ("TimeUS", "ROut", "POut", "YOut", "RDes", "PDes", "YDes"),
        )
        arm = _arm_records([1, 0], [0.5, 9.5])
        events = _ev_records([18], [5.0])
        result = RateLoopLogAnalysis(_log_data(rate, arm, events), _context()).analyse()
        assert result.available is True
        assert not result.outcomes

    def test_multiple_flights_are_all_graded(self) -> None:
        times = np.linspace(0.0, 10.0, 100)
        yaw = np.full(100, 0.05)
        yaw[(times >= 2.0) & (times < 4.0)] = 0.2
        yaw[(times >= 6.0) & (times < 8.0)] = 0.4
        rate = _rate_records(
            {"YOut": yaw},
            ("TimeUS", "ROut", "POut", "YOut", "RDes", "PDes", "YDes"),
        )
        arm = _arm_records([1, 0], [0.5, 9.5])
        events = _ev_records([28, 18, 28, 18], [2.0, 4.0, 6.0, 8.0])
        result = RateLoopLogAnalysis(_log_data(rate, arm, events), _context()).analyse()
        assert result.available is True
        assert len(result.outcomes) == 1
        assert result.outcomes[0].value == pytest.approx(np.sqrt(0.1))

    def test_open_not_landed_window_reaches_the_last_rate_sample(self) -> None:
        times = np.linspace(0.0, 10.0, 100)
        yaw = np.full(100, 0.05)
        yaw[times >= 5.0] = 1.0
        rate = _rate_records(
            {"YOut": yaw},
            ("TimeUS", "ROut", "POut", "YOut", "RDes", "PDes", "YDes"),
        )
        arm = _arm_records([1, 0], [0.5, 9.5])
        events = _ev_records([28], [5.0])
        result = RateLoopLogAnalysis(_log_data(rate, arm, events), _context()).analyse()
        assert result.available is True
        assert len(result.outcomes) == 1
        assert result.outcomes[0].value == pytest.approx(1.0)

    def test_no_arm_message_uses_in_flight_samples(self) -> None:
        times = np.linspace(0.0, 10.0, 100)
        yaw = np.full(100, 0.05)
        yaw[times < 2.0] = 1.0
        yaw[times > 8.0] = 1.0
        rate = _rate_records(
            {"YOut": yaw},
            ("TimeUS", "ROut", "POut", "YOut", "RDes", "PDes", "YDes"),
        )
        events = _ev_records([28, 18], [2.0, 8.0])
        result = RateLoopLogAnalysis(_log_data(rate, events=events), _context()).analyse()
        assert result.available is True
        assert not result.outcomes
        assert "No ARM message; in-flight samples were used" in result.reason

    def test_empty_arm_table_uses_all_samples(self) -> None:
        rate = _rate_records(
            {"ROut": np.full(100, 0.12)},
            ("TimeUS", "ROut", "POut", "YOut", "RDes", "PDes", "YDes"),
        )
        arm = np.array([], dtype=[("ArmState", "f8"), ("TimeUS", "f8")])
        result = RateLoopLogAnalysis(_log_data(rate, arm), _context()).analyse()
        assert result.available is True
        assert len(result.outcomes) == 1
        assert "No ARM message" in result.reason
