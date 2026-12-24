#!/usr/bin/env python3

"""
Tests for ardupilot_methodic_configurator/log_analysis/data_model_log_availability_check.py.

SPDX-FileCopyrightText: 2024-2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

import numpy as np
import pytest

from ardupilot_methodic_configurator.log_analysis.data_model_log_availability_check import (
    check_cpu_performance_message,
    get_pm_status,
    validate_configuration_steps_data,
    validate_fmt_schema,
)
from ardupilot_methodic_configurator.log_analysis.data_model_log_data import LogData, MessageSchema

# pylint: disable=redefined-outer-name


def _make_schema(fields: list[str]) -> MessageSchema:
    return MessageSchema(
        name="TEST",
        msg_type=1,
        length=4,
        format="f",
        fields=fields,
        stored_units=[""] * len(fields),
        scaled_units=[""] * len(fields),
        multipliers=[None] * len(fields),
        multipliers_applied_at_ingest=[False] * len(fields),
    )


@pytest.fixture
def schema_with_two_fields() -> MessageSchema:
    """Fixture providing a valid schema with two columns."""
    return _make_schema(["A", "B"])


@pytest.fixture
def matching_columns() -> np.ndarray:
    """Fixture providing matching structured columns for schema validation."""
    return np.array([(1, 2), (3, 4)], dtype=[("A", np.int32), ("B", np.int32)])


@pytest.fixture
def mismatching_columns() -> np.ndarray:
    """Fixture providing columns whose field names do not match the schema."""
    return np.array([(1, 4), (3, 5)], dtype=[("A", np.int32), ("C", np.int32)])


class TestValidateFmtSchema:
    """Validate FMT Schema with the rest of the log."""

    def test_field_mismatch_is_detected(self, schema_with_two_fields: MessageSchema, mismatching_columns: np.ndarray) -> None:
        """
        Validate field mismatch detection.

        GIVEN a schema and stored columns with different field names,

        WHEN the schema is validated,
        THEN a field mismatch issue should be reported.
        """
        schema = schema_with_two_fields
        columns = mismatching_columns

        result = validate_fmt_schema(schema, columns)

        assert result.valid is False
        assert "mismatch" in result.issues[0].lower()

    def test_matching_records_are_valid(self, schema_with_two_fields: MessageSchema, matching_columns: np.ndarray) -> None:
        """
        Validate matching schema records.

        GIVEN a schema and matching stored columns,

        WHEN the schema is validated,
        THEN no issues should be reported.
        """
        schema = schema_with_two_fields
        columns = matching_columns

        result = validate_fmt_schema(schema, columns)

        assert result.valid is True
        assert not result.issues


def test_pm_non_finite_values_are_reported_as_invalid() -> None:
    """NaN PM telemetry must not be treated as a valid performance report."""
    log_data = LogData()
    log_data.add_message_columns(
        "PM",
        np.array(
            [(np.nan, np.nan, np.nan, np.nan, np.nan, np.nan, np.nan)],
            dtype=[
                ("Load", "f8"),
                ("NLon", "f8"),
                ("MaxT", "f8"),
                ("Mem", "f8"),
                ("InE", "f8"),
                ("ErC", "f8"),
                ("ErrL", "f8"),
            ],
        ),
    )

    validation = check_cpu_performance_message(log_data)
    status = get_pm_status(log_data)

    assert validation.valid is False
    assert len(validation.issues) == 7
    assert all("non-finite telemetry values" in issue for issue in validation.issues)
    assert status is not None
    assert status.average_cpu_load == 0.0
    assert status.peak_cpu_load == 0.0
    assert status.scheduler_long_loops == 0
    assert status.max_loop_time_us == 0
    assert status.free_memory_bytes == 0
    assert status.healthy is None


@pytest.mark.parametrize("columns", [None, np.empty(0, dtype=[("Load", "f8")])])
def test_pm_status_is_unavailable_when_message_is_missing_or_empty(columns: np.ndarray | None) -> None:  # type: ignore[misc]
    """PM health is unavailable when no performance-monitor samples were logged."""
    log_data = LogData()
    if columns is not None:
        log_data.add_message_columns("PM", columns)

    assert get_pm_status(log_data) is None


@pytest.mark.parametrize(
    ("load", "memory", "healthy"),
    [
        ((70.0, 80.0), (10_001, 12_000), True),
        ((80.0, 80.0), (12_000, 12_000), False),
        ((60.0, 95.0), (12_000, 12_000), False),
        ((60.0, 90.0), (10_000, 12_000), False),
    ],
)
def test_pm_status_checks_all_health_limits_and_summarizes_samples(
    load: tuple[float, float], memory: tuple[int, int], healthy: bool
) -> None:
    """PM summary uses averages, peaks, sums and strict CPU/memory health limits."""
    log_data = LogData()
    log_data.add_message_columns(
        "PM",
        np.array(
            list(zip(load, (2, 3), (500, 900), memory, strict=True)),
            dtype=[("Load", "f8"), ("NLon", "i4"), ("MaxT", "i4"), ("Mem", "i4")],
        ),
    )

    status = get_pm_status(log_data)

    assert status is not None
    assert status.average_cpu_load == pytest.approx(sum(load) / 2)
    assert status.peak_cpu_load == max(load)
    assert status.scheduler_long_loops == 5
    assert status.max_loop_time_us == 900
    assert status.free_memory_bytes == min(memory)
    assert status.healthy is healthy


def test_pm_status_defaults_missing_optional_fields_and_leaves_health_unknown() -> None:
    """A partial PM schema summarizes available counters without claiming health."""
    log_data = LogData()
    log_data.add_message_columns(
        "PM",
        np.array([(4, 500), (6, 700)], dtype=[("NLon", "i4"), ("MaxT", "i4")]),
    )

    status = get_pm_status(log_data)

    assert status is not None
    assert status.average_cpu_load == 0.0
    assert status.peak_cpu_load == 0.0
    assert status.scheduler_long_loops == 10
    assert status.max_loop_time_us == 700
    assert status.free_memory_bytes == 0
    assert status.healthy is None


def test_pm_status_defaults_missing_loop_fields_without_reading_them() -> None:
    """PM schemas without NLon or MaxT keep their summary defaults."""
    log_data = LogData()
    log_data.add_message_columns(
        "PM",
        np.array([(70.0, 12_000)], dtype=[("Load", "f8"), ("Mem", "i4")]),
    )

    status = get_pm_status(log_data)

    assert status is not None
    assert status.average_cpu_load == pytest.approx(70.0)
    assert status.peak_cpu_load == pytest.approx(70.0)
    assert status.scheduler_long_loops == 0
    assert status.max_loop_time_us == 0
    assert status.free_memory_bytes == 12_000
    assert status.healthy is True


def test_pm_status_health_is_unknown_when_load_or_memory_is_missing() -> None:
    """Health requires both CPU load and free memory, even when one metric is available."""
    log_data = LogData()
    log_data.add_message_columns("PM", np.array([(70.0,)], dtype=[("Load", "f8")]))

    status = get_pm_status(log_data)

    assert status is not None
    assert status.average_cpu_load == pytest.approx(70.0)
    assert status.peak_cpu_load == pytest.approx(70.0)
    assert status.free_memory_bytes == 0
    assert status.healthy is None


@pytest.mark.parametrize(("mask", "counter"), [("InE", "ErC"), ("IntE", "ErrC")])
def test_pm_internal_errors_are_reported_for_each_firmware_schema(mask: str, counter: str) -> None:
    """Internal error masks and counts are recognized under their historical names."""
    log_data = LogData()
    log_data.add_message_columns("PM", np.array([(0, 0), (1, 3)], dtype=[(mask, "i4"), (counter, "i4")]))

    result = check_cpu_performance_message(log_data)

    assert not result.valid
    assert result.issues == [f"Internal firmware errors were detected ({mask})", "Internal error count: 3"]


@pytest.mark.parametrize("field", ["IntE", "ErrC"])
def test_pm_legacy_internal_error_fields_report_non_finite_values(field: str) -> None:
    """Unreadable historical error fields cannot silently pass validation."""
    log_data = LogData()
    log_data.add_message_columns("PM", np.array([(np.nan,)], dtype=[(field, "f8")]))

    result = check_cpu_performance_message(log_data)

    assert not result.valid
    assert result.issues == [f"{field} contains non-finite telemetry values"]


@pytest.mark.parametrize("error_count", [0, 3])
def test_pm_42_schema_reports_internal_errors_without_requiring_newer_fields(error_count: int) -> None:
    """The 4.2 PM schema remains readable with NLoop and no LR field."""
    fields = ["TimeUS", "NLon", "NLoop", "MaxT", "Mem", "Load", "ErrL", "IntE", "ErrC", "SPIC", "I2CC", "I2CI", "Ex"]
    columns = np.zeros(2, dtype=[(name, "u8") for name in fields])
    columns["NLoop"] = 4000
    columns["IntE"][1] = int(error_count > 0)
    columns["ErrC"][1] = error_count
    log_data = LogData()
    log_data.add_message_columns("PM", columns)

    result = check_cpu_performance_message(log_data)

    assert result.valid is (error_count == 0)
    assert result.issues == (
        ["Internal firmware errors were detected (IntE)", "Internal error count: 3"] if error_count else []
    )


def test_pm_prefers_current_error_fields_when_aliases_coexist() -> None:
    """A mixed schema reports each signal once using the preferred field."""
    log_data = LogData()
    log_data.add_message_columns(
        "PM", np.array([(1, 2, 3, 4)], dtype=[(name, "i4") for name in ("InE", "IntE", "ErC", "ErrC")])
    )

    result = check_cpu_performance_message(log_data)

    assert result.issues == ["Internal firmware errors were detected (InE)", "Internal error count: 3"]


@pytest.mark.parametrize(
    ("field", "values", "expected_issues"),
    [
        ("InE", (0, 0), []),
        ("IntE", (0, 0), []),
        ("ErC", (0, 0), []),
        ("ErrC", (0, 0), []),
        ("InE", (1, 0), ["Internal firmware errors were detected (InE)"]),
        ("IntE", (1, 0), ["Internal firmware errors were detected (IntE)"]),
        ("ErC", (3, 2), ["Internal error count: 3"]),
        ("ErrC", (3, 2), ["Internal error count: 3"]),
    ],
)
def test_pm_reports_each_internal_error_signal_independently(
    field: str, values: tuple[int, int], expected_issues: list[str]
) -> None:
    """
    Report each internal-error signal independently.

    GIVEN a single current or legacy PM internal-error field,
    WHEN the log is validated,
    THEN zero values pass and nonzero values report the peak rather than the sum or last sample.
    """
    log_data = LogData()
    log_data.add_message_columns("PM", np.array([(value,) for value in values], dtype=[(field, "u4")]))

    result = check_cpu_performance_message(log_data)

    assert result.valid is (not expected_issues)
    assert result.issues == expected_issues


@pytest.mark.parametrize(("mask", "counter"), [("InE", "ErC"), ("InE", "ErrC"), ("IntE", "ErC"), ("IntE", "ErrC")])
def test_pm_resolves_mask_and_counter_aliases_independently(mask: str, counter: str) -> None:
    """
    Resolve the mask and count field names independently.

    GIVEN current or legacy names selected independently for mask and count,
    WHEN the PM fields are validated,
    THEN both signals are reported without requiring a matching name pair.
    """
    log_data = LogData()
    log_data.add_message_columns("PM", np.array([(1, 7)], dtype=[(mask, "u4"), (counter, "u4")]))

    result = check_cpu_performance_message(log_data)

    assert not result.valid
    assert result.issues == [f"Internal firmware errors were detected ({mask})", "Internal error count: 7"]


def test_pm_does_not_fall_back_to_legacy_errors_when_current_fields_are_zero() -> None:
    """
    Prefer present current fields even when their values are zero.

    GIVEN zero current error fields alongside nonzero legacy aliases,
    WHEN PM error signals are checked,
    THEN field presence determines precedence even when the preferred values are zero.
    """
    log_data = LogData()
    log_data.add_message_columns(
        "PM", np.array([(0, 1, 0, 9)], dtype=[(name, "u4") for name in ("InE", "IntE", "ErC", "ErrC")])
    )

    result = check_cpu_performance_message(log_data)

    assert result.valid
    assert not result.issues


@pytest.mark.parametrize("field", ["InE", "IntE", "ErC", "ErrC"])
@pytest.mark.parametrize("invalid_value", [np.nan, np.inf, -np.inf])
def test_pm_reports_non_finite_error_samples_without_reducing_them(field: str, invalid_value: float) -> None:
    """
    Diagnose non-finite error samples before numerical reduction.

    GIVEN a PM error field with both finite and non-finite samples,
    WHEN the log is validated,
    THEN it reports unreadable telemetry instead of reducing or converting the invalid samples.
    """
    log_data = LogData()
    log_data.add_message_columns("PM", np.array([(1.0,), (invalid_value,)], dtype=[(field, "f8")]))

    result = check_cpu_performance_message(log_data)

    assert not result.valid
    assert result.issues == [f"{field} contains non-finite telemetry values"]


def test_pm_error_signals_preserve_report_order() -> None:
    """PM error findings retain the established order used by reports and snapshots."""
    log_data = LogData()
    log_data.add_message_columns(
        "PM",
        np.array(
            [(25.0, 3, 10, 0, 20_000, 1, 2, 42)],
            dtype=[
                ("Load", "f8"),
                ("NLon", "i4"),
                ("NL", "i4"),
                ("MaxT", "i4"),
                ("Mem", "i4"),
                ("InE", "i4"),
                ("ErC", "i4"),
                ("ErrL", "i4"),
            ],
        ),
    )

    validation = check_cpu_performance_message(log_data)

    assert validation.issues == [
        "Internal firmware errors were detected (InE)",
        "Internal error count: 2",
        "An internal error line was recorded (ErrL)",
        "Detected 3 scheduler long loops",
    ]


@pytest.mark.parametrize("loops_field", ["NL", "NLoop"])
@pytest.mark.parametrize(
    ("long_loops", "expected_issues"),
    [
        ((0, 0, 0), []),
        ((2, 0, 0), []),
        ((600, 600, 600), []),
        ((0, 601, 0), ["Detected 601 scheduler long loops"]),
        ((10, 601, 20), ["Detected 631 scheduler long loops"]),
    ],
)
def test_pm_warns_about_long_loops_only_above_the_documented_share(
    loops_field: str, long_loops: tuple[int, ...], expected_issues: list[str]
) -> None:
    """
    Accept the few long loops of a healthy flight controller.

    GIVEN PM intervals of 4000 loops, with the loop count under its current or older name,
    WHEN the log is validated,
    THEN long loops are reported only when they are more than 15 % of an interval, even if the whole log is below that.
    """
    log_data = LogData()
    log_data.add_message_columns(
        "PM", np.array([(count, 4000) for count in long_loops], dtype=[("NLon", "u2"), (loops_field, "u2")])
    )

    result = check_cpu_performance_message(log_data)

    assert result.valid is (not expected_issues)
    assert result.issues == expected_issues


def test_pm_long_loops_without_a_loop_count_are_not_reported() -> None:
    """
    Do not judge long loops when their share is unknown.

    GIVEN a PM message with long loops but without the number of loops,
    WHEN the log is validated,
    THEN no issue is reported, and the summary still counts the long loops.
    """
    log_data = LogData()
    log_data.add_message_columns("PM", np.array([(3,)], dtype=[("NLon", "u2")]))

    status = get_pm_status(log_data)

    assert check_cpu_performance_message(log_data).valid
    assert status is not None
    assert status.scheduler_long_loops == 3


class TestValidateConfigurationSteps:
    """Validate configuration steps using extracted log data."""

    def test_missing_configuration_steps_is_handled(self) -> None:
        """
        Return no validation results for empty configuration steps.

        GIVEN no configuration steps are available,

        WHEN validation is requested,
        THEN the function should return an empty result list.
        """
        log_data = LogData()

        assert not validate_configuration_steps_data(log_data, configuration_steps={})

    def test_required_message_missing_invalidates_step(self) -> None:
        """
        Mark a step invalid when a required message is missing.

        GIVEN a required message is missing from the log,

        WHEN the configuration step is validated,
        THEN the step should be marked invalid.
        """
        log_data = LogData()
        log_data.add_message_columns("TEST", np.array([(1,)], dtype=[("A", np.int32)]), _make_schema(["A"]))

        results = validate_configuration_steps_data(
            log_data,
            {
                "demo.step": {
                    "blog_text": "Demo",
                    "related_bin_messages": {
                        "TEST": {"name": "Demo message", "required": True},
                        "MISSING": {"name": "Missing message", "required": True},
                    },
                }
            },
        )

        assert len(results) == 1
        assert results[0].valid is False
        assert results[0].message_results["TEST"].valid is True
        assert results[0].message_results["MISSING"].valid is False
        assert results[0].message_results["MISSING"].issues == ["Schema not found"]

    def test_valid_required_message_keeps_step_valid(self) -> None:
        """
        Keep a step valid when required data matches.

        GIVEN a required message exists and matches its schema,

        WHEN the configuration step is validated,
        THEN the step should remain valid.
        """
        log_data = LogData()
        log_data.add_message_columns("TEST", np.array([(1,)], dtype=[("A", np.int32)]), _make_schema(["A"]))

        results = validate_configuration_steps_data(
            log_data,
            {
                "demo.step": {
                    "blog_text": "Demo",
                    "related_bin_messages": {
                        "TEST": {"name": "Demo message", "required": True},
                    },
                }
            },
        )

        assert len(results) == 1
        assert results[0].valid is True
        assert results[0].message_results["TEST"].valid is True

    def test_missing_optional_message_does_not_invalidate_step(self) -> None:
        """
        Ignore missing optional messages during validation.

        GIVEN an optional message is absent from the log,

        WHEN the configuration step is validated,
        THEN the step should still be valid.
        """
        log_data = LogData()

        results = validate_configuration_steps_data(
            log_data,
            {
                "demo.step": {
                    "blog_text": "Demo",
                    "related_bin_messages": {
                        "OPTIONAL": {"name": "Optional message", "required": False},
                    },
                }
            },
        )

        assert len(results) == 1
        assert results[0].valid is True
        assert results[0].message_results["OPTIONAL"].valid is True
        assert results[0].message_results["OPTIONAL"].issues == []
