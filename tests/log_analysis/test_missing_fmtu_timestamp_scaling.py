#!/usr/bin/env python3

"""
Tests for missing FMTU timestamp-scaling detection and consumer handling.

SPDX-FileCopyrightText: 2026 ArduPilot Methodic Configurator Contributors

SPDX-License-Identifier: GPL-3.0-or-later
"""

from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import numpy as np
import pytest
from pymavlink import mavutil

from ardupilot_methodic_configurator import backend_bin_log
from ardupilot_methodic_configurator.log_analysis.data_model_auto_dynamic_notch import (
    AutoDynamicNotchLogAnalysis,
    AutoDynamicNotchLogAvailabilityModel,
)
from ardupilot_methodic_configurator.log_analysis.data_model_availability_attitude_saturation import (
    AttitudeSaturationLogAnalysis,
)
from ardupilot_methodic_configurator.log_analysis.data_model_availability_err import (
    ErrLogAnalysis,
    ErrLogAvailabilityModel,
)
from ardupilot_methodic_configurator.log_analysis.data_model_availability_esc import (
    EscLogAnalysis,
    EscLogAvailabilityModel,
)
from ardupilot_methodic_configurator.log_analysis.data_model_availability_gnss import GPSLogAvailabilityModel
from ardupilot_methodic_configurator.log_analysis.data_model_availability_plane_landing import (
    PlaneLandingAnalysis,
    PlaneLandingAvailabilityModel,
)
from ardupilot_methodic_configurator.log_analysis.data_model_availability_power import PowerLogAnalysis
from ardupilot_methodic_configurator.log_analysis.data_model_log_analysis import analyze_log
from ardupilot_methodic_configurator.log_analysis.data_model_log_analysis_context import LogAnalysisContext
from ardupilot_methodic_configurator.log_analysis.data_model_log_availability_check import validate_fmt_schema
from ardupilot_methodic_configurator.log_analysis.data_model_log_data import (
    LogData,
    MessageSchema,
    MissingTimestampScalingError,
)
from ardupilot_methodic_configurator.log_analysis.data_model_parameter_history import ParameterChange, ParameterHistory
from ardupilot_methodic_configurator.log_analysis.data_model_plane_flight_segment import PlaneFlightSegmentDetector
from ardupilot_methodic_configurator.log_analysis.data_model_rate_loop import RateLoopLogAnalysis


def _unverified_schema(
    name: str,
    fields: list[str],
    fmt: str,
    *,
    scaled_units: list[str] | None = None,
) -> MessageSchema:
    return MessageSchema(
        name=name,
        msg_type=1,
        length=16,
        format=fmt,
        fields=fields,
        stored_units=["" for _ in fields],
        scaled_units=scaled_units or ["" for _ in fields],
        multipliers=[None for _ in fields],
        multipliers_applied_at_ingest=[False for _ in fields],
        unverified_scaling_fields=("TimeUS",),
    )


def _verified_schema(name: str, fields: list[str], fmt: str) -> MessageSchema:
    return MessageSchema(
        name=name,
        msg_type=2,
        length=16,
        format=fmt,
        fields=fields,
        stored_units=["us" if field == "TimeUS" else "" for field in fields],
        scaled_units=["s" if field == "TimeUS" else "" for field in fields],
        multipliers=[1e-6 if field == "TimeUS" else None for field in fields],
        multipliers_applied_at_ingest=[False for _ in fields],
    )


def _array(rows: list[tuple[Any, ...]], dtype: list[tuple[str, str]]) -> np.ndarray:
    return np.array(rows, dtype=dtype)


def _context(
    parameters: dict[str, float] | None = None,
    parameter_history: ParameterHistory | None = None,
) -> LogAnalysisContext:
    return LogAnalysisContext(
        configuration_steps={},
        parameters=parameters or {},
        vehicle_components={},
        apm_doc={},
        parameter_history=parameter_history or ParameterHistory(),
    )


def _strip_fmtu_packets(fixture: Path, destination: Path) -> Path:
    """Copy a DataFlash .bin file with all FMTU packets removed."""
    mlog = mavutil.mavlink_connection(str(fixture))
    fmtu_id = mlog.name_to_id["FMTU"]
    formats = mlog.formats
    mlog.close()

    raw = fixture.read_bytes()
    stripped = bytearray()
    idx = 0
    while idx + 3 <= len(raw):
        if raw[idx] == 0xA3 and raw[idx + 1] == 0x95:
            fmt = formats.get(raw[idx + 2])
            if fmt is not None and fmt.len > 0:
                if raw[idx + 2] != fmtu_id:
                    stripped.extend(raw[idx : idx + fmt.len])
                idx += fmt.len
                continue
        stripped.append(raw[idx])
        idx += 1
    stripped.extend(raw[idx:])
    destination.write_bytes(stripped)
    return destination


class TestLogDataTimestampScalingVerification:
    """Verify LogData and MessageSchema guard unverified TimeUS scaling cleanly."""

    def test_unverified_timeus_raises_on_scaled_read_but_allows_raw_read(self) -> None:
        """
        Reject scaled TimeUS access without verified scaling while keeping raw access usable.

        GIVEN: A LogData instance whose GPS schema lacks verified TimeUS scaling
        WHEN: Callers request TimeUS with scaled=True vs scaled=False and via iter_message_records
        THEN: scaled=True raises MissingTimestampScalingError while scaled=False returns raw microseconds
        """
        log_data = LogData()
        columns = _array([(1_000_000, 10.0), (2_000_000, 12.0)], [("TimeUS", "<u8"), ("Spd", "<f4")])
        log_data.add_message_columns(
            "GPS",
            columns,
            _unverified_schema("GPS", ["TimeUS", "Spd"], "Qf", scaled_units=["s", "m/s"]),
        )

        assert log_data.has_verified_timestamp_scaling("GPS", "TimeUS") is False
        assert log_data.unverified_timestamp_messages() == ("GPS",)
        assert list(log_data.get_field("GPS", "TimeUS", scaled=False)) == [1_000_000, 2_000_000]
        assert list(log_data.iter_message_records("GPS", scaled=False)) == [
            {"TimeUS": 1_000_000, "Spd": 10.0},
            {"TimeUS": 2_000_000, "Spd": 12.0},
        ]

        with pytest.raises(MissingTimestampScalingError, match=r"GPS\.TimeUS"):
            log_data.get_field("GPS", "TimeUS", scaled=True)

        with pytest.raises(MissingTimestampScalingError, match=r"GPS\.TimeUS"):
            next(log_data.iter_message_records("GPS", scaled=True))

    def test_synthetic_prescaled_schemas_and_empty_schemas_remain_supported(self) -> None:
        """
        Preserve compatibility for synthetic unit-test LogData objects.

        GIVEN: LogData without schemas or with a pre-scaled s->s MessageSchema
        WHEN: TimeUS is read with scaled=True
        THEN: Values are treated as verified canonical seconds without raising
        """
        log_data = LogData()
        log_data.add_message_columns("GPS", _array([(10.0,), (20.0,)], [("TimeUS", "<f8")]))
        prescaled_schema = MessageSchema(
            name="BARO",
            msg_type=10,
            length=8,
            format="Q",
            fields=["TimeUS"],
            stored_units=["s"],
            scaled_units=["s"],
            multipliers=[None],
            multipliers_applied_at_ingest=[False],
        )
        log_data.add_message_columns("BARO", _array([(1.5,), (2.5,)], [("TimeUS", "<f8")]), prescaled_schema)

        assert log_data.has_verified_timestamp_scaling("GPS", "TimeUS") is True
        assert log_data.has_verified_timestamp_scaling("BARO", "TimeUS") is True
        assert list(log_data.get_field("GPS", "TimeUS")) == [10.0, 20.0]
        assert list(log_data.get_field("BARO", "TimeUS")) == [1.5, 2.5]

    def test_parameter_history_rejects_timestamp_lookup_when_parm_timeus_is_unverified(self) -> None:
        """
        Protect mid-flight parameter change lookups when PARM.TimeUS lacks FMTU scaling.

        GIVEN: A ParameterHistory with timestamp_scaling_verified=False and a parameter change
        WHEN: latest_values, unchanged parameter lookup, and changed parameter value_at are called
        THEN: latest_values and unchanged lookups succeed while changed value_at raises MissingTimestampScalingError
        """
        history = ParameterHistory(
            initial_values={"FIXED_PARAM": 1.0, "CHANGED_PARAM": 2.0},
            changes={"CHANGED_PARAM": (ParameterChange(10_000_000.0, 3.0),)},
            timestamp_scaling_verified=False,
        )

        assert history.latest_values == {"FIXED_PARAM": 1.0, "CHANGED_PARAM": 3.0}
        assert history.value_at("FIXED_PARAM", 5.0) == 1.0
        with pytest.raises(MissingTimestampScalingError, match=r"PARM\.TimeUS"):
            history.value_at("CHANGED_PARAM", 5.0)

    def test_validate_fmt_schema_reports_missing_fmtu_timestamp_scaling(self) -> None:
        """Report missing TimeUS FMTU scaling during FMT schema validation."""
        schema = _unverified_schema("GPS", ["TimeUS", "Spd"], "Qf")
        columns = _array([(1_000_000, 10.0)], [("TimeUS", "<u8"), ("Spd", "<f4")])

        validation = validate_fmt_schema(schema, columns)

        assert validation.valid is False
        assert any("FMTU" in issue and "TimeUS" in issue for issue in validation.issues)


class TestDownstreamAnalysesHandleMissingFmtuScaling:
    """Ensure every downstream analysis surfaces uncertainty instead of reading raw microseconds."""

    def test_plane_flight_segment_and_landing_reject_unverified_required_timestamps(self) -> None:
        """Plane segmentation and landing analysis reject unverified GPS/LAND/MODE TimeUS without microseconds bug."""
        log_data = LogData(vehicle_type="ArduPlane", firmware_version=(4, 7, 0))
        log_data.add_message_columns(
            "GPS",
            _array([(10_000_000, 20.0), (50_000_000, 20.0)], [("TimeUS", "<u8"), ("Spd", "<f4")]),
            _unverified_schema("GPS", ["TimeUS", "Spd"], "Qf"),
        )
        log_data.add_message_columns(
            "BARO",
            _array([(10_000_000, 50.0)], [("TimeUS", "<u8"), ("Alt", "<f4")]),
            _verified_schema("BARO", ["TimeUS", "Alt"], "Qf"),
        )
        log_data.add_message_columns(
            "LAND",
            _array([(20_000_000, 1)], [("TimeUS", "<u8"), ("stage", "i1")]),
            _verified_schema("LAND", ["TimeUS", "stage"], "Qb"),
        )
        log_data.add_message_columns(
            "MODE",
            _array([(15_000_000, 15)], [("TimeUS", "<u8"), ("ModeNum", "<u2")]),
            _verified_schema("MODE", ["TimeUS", "ModeNum"], "QH"),
        )

        segmentation = PlaneFlightSegmentDetector.detect(log_data, {})
        availability = PlaneLandingAvailabilityModel(log_data, _context()).check()
        analysis = PlaneLandingAnalysis(log_data, _context()).analyse()

        assert segmentation.available is False
        assert segmentation.reason is not None
        assert "FMTU" in segmentation.reason
        assert availability.available is False
        assert any("FMTU" in issue.message and "GPS.TimeUS" in issue.message for issue in availability.issues)
        assert analysis.available is False
        assert "FMTU" in analysis.reason

    def test_plane_landing_surfaces_warning_when_optional_msg_lacks_fmtu_scaling(self) -> None:
        """
        Communicate excluded optional landing telemetry rather than silently dropping MSG aborts/flares.

        GIVEN: Verified GPS/BARO/LAND/MODE streams and an MSG stream lacking FMTU TimeUS scaling
        WHEN: PlaneLandingAvailabilityModel and PlaneLandingAnalysis evaluate the log
        THEN: Availability warns about MSG.TimeUS and analysis finishes with an explicit MSG.TimeUS warning
        """
        log_data = LogData(vehicle_type="ArduPlane", firmware_version=(4, 7, 0))
        log_data.add_message_columns(
            "GPS",
            _array([(10_000_000, 20.0), (15_000_000, 20.0), (25_000_000, 20.0)], [("TimeUS", "<u8"), ("Spd", "<f4")]),
            _verified_schema("GPS", ["TimeUS", "Spd"], "Qf"),
        )
        log_data.add_message_columns(
            "BARO",
            _array([(12_000_000, 40.0), (22_000_000, 5.0)], [("TimeUS", "<u8"), ("Alt", "<f4")]),
            _verified_schema("BARO", ["TimeUS", "Alt"], "Qf"),
        )
        log_data.add_message_columns(
            "LAND",
            _array([(14_000_000, 1), (20_000_000, 3)], [("TimeUS", "<u8"), ("stage", "i1")]),
            _verified_schema("LAND", ["TimeUS", "stage"], "Qb"),
        )
        log_data.add_message_columns(
            "MODE",
            _array([(10_000_000, 15)], [("TimeUS", "<u8"), ("ModeNum", "<u2")]),
            _verified_schema("MODE", ["TimeUS", "ModeNum"], "QH"),
        )
        log_data.add_message_columns(
            "MSG",
            _array([(18_000_000, b"Landing aborted")], [("TimeUS", "<u8"), ("Message", "S32")]),
            _unverified_schema("MSG", ["TimeUS", "Message"], "QZ"),
        )

        availability = PlaneLandingAvailabilityModel(log_data, _context()).check()
        analysis = PlaneLandingAnalysis(log_data, _context()).analyse()

        assert availability.available is False
        assert any("MSG.TimeUS" in issue.message for issue in availability.issues)
        assert analysis.available is True
        assert "MSG.TimeUS" in analysis.reason
        assert any(outcome.severity == "warning" and "MSG.TimeUS" in outcome.message for outcome in analysis.outcomes)

    def test_subsystem_models_surface_unverified_timeus_without_crashing(self) -> None:
        """
        Verify ERR, ESC, Power, RateLoop, GNSS, AttitudeSaturation, and AutoDynamicNotch handle missing FMTU.

        GIVEN: Messages with TimeUS lacking FMTU scaling
        WHEN: Each subsystem availability and analysis model runs
        THEN: None crashes and each reports unavailability or skips timestamped checks explicitly
        """
        log_data = LogData(vehicle_type="ArduCopter")
        log_data.add_message_columns(
            "ERR",
            _array([(1_000_000, 10, 1)], [("TimeUS", "<u8"), ("Subsys", "u1"), ("ECode", "u1")]),
            _unverified_schema("ERR", ["TimeUS", "Subsys", "ECode"], "QBB"),
        )
        log_data.add_message_columns(
            "ESC",
            _array(
                [(1_000_000, 0, 0, 1.0, 2.0)],
                [("TimeUS", "<u8"), ("Instance", "u1"), ("RPM", "i4"), ("Curr", "f4"), ("Err", "f4")],
            ),
            _unverified_schema("ESC", ["TimeUS", "Instance", "RPM", "Curr", "Err"], "QBiff"),
        )
        log_data.add_message_columns(
            "POWR",
            _array([(1_000_000, 5.0, 5.0)], [("TimeUS", "<u8"), ("Vcc", "f4"), ("VServo", "f4")]),
            _verified_schema("POWR", ["TimeUS", "Vcc", "VServo"], "Qff"),
        )
        log_data.add_message_columns(
            "ARM",
            _array([(500_000, 1)], [("TimeUS", "<u8"), ("ArmState", "u1")]),
            _unverified_schema("ARM", ["TimeUS", "ArmState"], "QB"),
        )
        log_data.add_message_columns(
            "RATE",
            _array(
                [(i * 100_000, 0.0, 0.0, 0.0, 0.0, 0.0, 0.0) for i in range(20)],
                [
                    ("TimeUS", "<u8"),
                    ("ROut", "f4"),
                    ("POut", "f4"),
                    ("YOut", "f4"),
                    ("RDes", "f4"),
                    ("PDes", "f4"),
                    ("YDes", "f4"),
                ],
            ),
            _verified_schema("RATE", ["TimeUS", "ROut", "POut", "YOut", "RDes", "PDes", "YDes"], "Qffffff"),
        )
        log_data.add_message_columns(
            "UBX1",
            _array([(1_000_000, 5)], [("TimeUS", "<u8"), ("jamInd", "u1")]),
            _unverified_schema("UBX1", ["TimeUS", "jamInd"], "QB"),
        )
        context = _context(
            parameters={"ATC_RAT_RLL_P": 0.1, "ATC_RAT_PIT_P": 0.1, "ATC_RAT_YAW_P": 0.1},
        )

        err_avail = ErrLogAvailabilityModel(log_data, context).check()
        err_result = ErrLogAnalysis(log_data, context).analyse()
        esc_avail = EscLogAvailabilityModel(log_data, context).check()
        esc_result = EscLogAnalysis(log_data, context).analyse()
        power_result = PowerLogAnalysis(log_data, context).analyse()
        rate_result = RateLoopLogAnalysis(log_data, context).analyse()
        gnss_avail = GPSLogAvailabilityModel(log_data, context).check()
        sat_result = AttitudeSaturationLogAnalysis(log_data, context).analyse()
        notch_avail = AutoDynamicNotchLogAvailabilityModel(log_data, context).check()
        notch_result = AutoDynamicNotchLogAnalysis(log_data, context).analyse()

        assert any("ERR.TimeUS" in issue.message for issue in err_avail.issues)
        assert err_result.available is False
        assert "ERR.TimeUS" in err_result.reason
        assert any("ESC.TimeUS" in issue.message for issue in esc_avail.issues)
        assert "FMTU" in esc_result.reason
        assert power_result.available is False
        assert "ARM.TimeUS" in power_result.reason
        assert "ARM.TimeUS" in rate_result.reason
        assert any("UBX1.jamInd" in issue.message and "FMTU" in issue.message for issue in gnss_avail.issues)
        assert sat_result.available is False
        assert "ARM.TimeUS" in sat_result.reason
        assert notch_avail.available is False
        assert notch_result.available is False

    def test_extract_schemas_marks_missing_fmtu_timeus_unverified(self) -> None:
        """
        Mark TimeUS as unverified when FMTU metadata is absent or incomplete.

        GIVEN: An FMT schema whose TimeUS field has no fixed multiplier and lacks a valid FMTU multiplier
        WHEN: extract_schemas runs
        THEN: TimeUS is recorded in unverified_scaling_fields and schema.has_verified_scaling returns False
        """
        mock_fmt = SimpleNamespace(
            name="MSG",
            type=99,
            len=72,
            format="QZ",
            columns=["TimeUS", "Message"],
            units=["s?", ""],
            msg_mults=[None, None],
        )
        mock_mlog = SimpleNamespace(formats={"MSG": mock_fmt}, mult_lookup={"F": 1e-6}, unit_lookup={"s": "s"})
        log_data = LogData()
        log_data.msg_count["MSG"] = 2

        backend_bin_log.extract_schemas(cast("Any", mock_mlog), log_data, {})

        schema = log_data.schemas["MSG"]
        assert schema.unverified_scaling_fields == ("TimeUS",)
        assert schema.has_verified_scaling("TimeUS") is False
        assert log_data.has_verified_timestamp_scaling("MSG", "TimeUS") is False

    def test_extract_log_without_fmtu_blocks_unscaled_microsecond_duration(self, tmp_path: Path) -> None:
        """
        Prevent real .bin logs without FMTU from leaking raw microseconds as seconds.

        GIVEN: A real DataFlash .bin file with all FMTU packets removed
        WHEN: extract_log parses the log
        THEN: Unverified TimeUS messages are tracked, duration is omitted rather than microseconds,
              and scaled TimeUS reads raise MissingTimestampScalingError while raw reads succeed
        """
        fixture = Path(__file__).parent.parent / "fixtures" / "backend_log_80k.bin"
        no_fmtu_bin = _strip_fmtu_packets(fixture, tmp_path / "no_fmtu.bin")

        log_data = backend_bin_log.extract_log(str(no_fmtu_bin))

        assert "BAT" in log_data.unverified_timestamp_messages()
        assert log_data.flight_duration_sec is None
        assert log_data.parameter_history is not None
        assert log_data.parameter_history.timestamp_scaling_verified is False
        assert len(log_data.get_field("BAT", "TimeUS", scaled=False)) > 0
        with pytest.raises(MissingTimestampScalingError, match="FMTU"):
            log_data.get_field("BAT", "TimeUS", scaled=True)

    def test_analyze_log_completes_safely_on_real_bin_without_fmtu(self, tmp_path: Path) -> None:
        """
        End-to-end analyze_log() must not crash or fabricate microsecond-scale findings when FMTU is stripped.

        GIVEN: A real DataFlash log stripped of FMTU packets and extracted via extract_log()
        WHEN: analyze_log() runs full log availability and analysis models
        THEN: analyze_log() completes cleanly with zero uncaught errors and availability flags FMTU issues
        """
        fixture = Path(__file__).parent.parent / "fixtures" / "backend_log_80k.bin"
        no_fmtu_bin = _strip_fmtu_packets(fixture, tmp_path / "stripped_fmtu.bin")
        log_data = backend_bin_log.extract_log(str(no_fmtu_bin))

        summary = analyze_log(
            log_data, _context(parameters=log_data.parameter_history.latest_values if log_data.parameter_history else {})
        )

        assert summary.availability_results
        assert any("FMTU" in issue.message for res in summary.availability_results for issue in res.issues)
