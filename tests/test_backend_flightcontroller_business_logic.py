#!/usr/bin/env python3

"""
Unit tests for pure business logic functions.

These tests verify the business logic without needing hardware or SITL.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2024-2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

from math import isnan

import pytest

from ardupilot_methodic_configurator.backend_flightcontroller_business_logic import (
    calculate_motor_sequence_number,
    calculate_voltage_thresholds,
    convert_battery_telemetry_units,
    firmware_replaces_baud_rate_at_boot,
    get_enabled_battery_ids,
    get_frame_info,
    is_battery_monitoring_enabled,
    parameter_requires_reboot,
    validate_battery_voltage,
    validate_motor_test_duration,
    validate_throttle_percentage,
    vehicle_parameter_name,
)


class TestVoltageThresholds:
    """Test battery voltage threshold calculations."""

    def test_with_valid_parameters(self) -> None:
        """
        Test voltage threshold extraction with valid parameters.

        Given a parameter dict with voltage thresholds
        When calculating thresholds
        Then correct min and max voltages are returned.
        """
        params = {"BATT_ARM_VOLT": 10.5, "MOT_BAT_VOLT_MAX": 25.2}
        min_v, max_v = calculate_voltage_thresholds(params)
        assert min_v == 10.5
        assert max_v == 25.2

    def test_with_missing_parameters(self) -> None:
        """
        Test voltage threshold extraction with missing parameters.

        Given an empty parameter dict
        When calculating thresholds
        Then default values (0.0) are returned.
        """
        min_v, max_v = calculate_voltage_thresholds({})
        assert min_v == 0.0
        assert max_v == 0.0

    def test_with_partial_parameters(self) -> None:
        """
        Test voltage threshold extraction with only one parameter.

        Given a parameter dict with only min voltage
        When calculating thresholds
        Then min voltage is returned and max is default.
        """
        params = {"BATT_ARM_VOLT": 11.1}
        min_v, max_v = calculate_voltage_thresholds(params)
        assert min_v == 11.1
        assert max_v == 0.0

    def test_quadplane_uses_q_m_bat_volt_max(self) -> None:
        """
        A QuadPlane's maximum motor test voltage comes from Q_M_BAT_VOLT_MAX.

        GIVEN: An ArduPlane with Q_M_BAT_VOLT_MAX set and no MOT_BAT_VOLT_MAX parameter
        WHEN: Calculating voltage thresholds for ArduPlane
        THEN: The maximum voltage is Q_M_BAT_VOLT_MAX
        """
        params = {"BATT_ARM_VOLT": 14.8, "Q_M_BAT_VOLT_MAX": 16.8}
        assert calculate_voltage_thresholds(params, "ArduPlane") == (14.8, 16.8)

    def test_copter_ignores_q_m_bat_volt_max(self) -> None:
        """
        An ArduCopter keeps using MOT_BAT_VOLT_MAX.

        GIVEN: Parameters containing both MOT_BAT_VOLT_MAX and Q_M_BAT_VOLT_MAX
        WHEN: Calculating voltage thresholds for ArduCopter
        THEN: The maximum voltage is MOT_BAT_VOLT_MAX
        """
        params = {"BATT_ARM_VOLT": 10.5, "MOT_BAT_VOLT_MAX": 25.2, "Q_M_BAT_VOLT_MAX": 16.8}
        assert calculate_voltage_thresholds(params, "ArduCopter") == (10.5, 25.2)

    def test_normal_plane_thresholds_are_unchanged(self) -> None:
        """
        A fixed-wing plane without QuadPlane parameters keeps the previous thresholds.

        GIVEN: An ArduPlane without Q_M_BAT_VOLT_MAX or MOT_BAT_VOLT_MAX parameters
        WHEN: Calculating voltage thresholds for ArduPlane
        THEN: The maximum voltage defaults to 0.0 exactly as before QuadPlane support
        """
        params = {"BATT_ARM_VOLT": 11.1}
        assert calculate_voltage_thresholds(params, "ArduPlane") == calculate_voltage_thresholds(params) == (11.1, 0.0)

    @pytest.mark.parametrize("vehicle_type", ["ArduCopter", "Heli", "Rover", ""])
    def test_non_plane_vehicles_keep_mot_bat_volt_max(self, vehicle_type: str) -> None:
        """
        Copter, Heli, Rover and unknown vehicles keep reading MOT_BAT_VOLT_MAX.

        GIVEN: Parameters with BATT_ARM_VOLT and MOT_BAT_VOLT_MAX
        WHEN: Calculating voltage thresholds for a non-plane vehicle
        THEN: The thresholds are BATT_ARM_VOLT and MOT_BAT_VOLT_MAX
        """
        params = {"BATT_ARM_VOLT": 10.5, "MOT_BAT_VOLT_MAX": 25.2}
        assert calculate_voltage_thresholds(params, vehicle_type) == (10.5, 25.2)


class TestVehicleParameterName:
    """Multicopter parameter names map to the QuadPlane Q_ parameter group."""

    @pytest.mark.parametrize(
        ("copter_name", "plane_name"),
        [
            ("FRAME_CLASS", "Q_FRAME_CLASS"),
            ("FRAME_TYPE", "Q_FRAME_TYPE"),
            ("MOT_SPIN_ARM", "Q_M_SPIN_ARM"),
            ("MOT_SPIN_MIN", "Q_M_SPIN_MIN"),
            ("MOT_BAT_VOLT_MAX", "Q_M_BAT_VOLT_MAX"),
            ("BATT_ARM_VOLT", "BATT_ARM_VOLT"),
            ("SERVO1_FUNCTION", "SERVO1_FUNCTION"),
        ],
    )
    def test_arduplane_uses_quadplane_parameter_names(self, copter_name: str, plane_name: str) -> None:
        """
        ArduPlane frame and motor parameters live in the Q_ group.

        GIVEN: An ArduCopter frame, motor or shared parameter name
        WHEN: It is translated for ArduPlane
        THEN: Frame and motor names gain the Q_ prefix and shared names are unchanged
        """
        assert vehicle_parameter_name(copter_name, "ArduPlane") == plane_name

    @pytest.mark.parametrize("vehicle_type", ["ArduCopter", "Heli", ""])
    def test_other_vehicles_keep_copter_parameter_names(self, vehicle_type: str) -> None:
        """
        Non-plane vehicles keep the ArduCopter parameter names.

        GIVEN: A non-ArduPlane or unknown vehicle type
        WHEN: A motor parameter name is translated
        THEN: The name is unchanged
        """
        assert vehicle_parameter_name("MOT_SPIN_ARM", vehicle_type) == "MOT_SPIN_ARM"
        assert vehicle_parameter_name("FRAME_CLASS", vehicle_type) == "FRAME_CLASS"


class TestParameterRequiresReboot:
    """Test which parameter changes only take effect after a reboot."""

    @pytest.mark.parametrize("param_name", ["Q_FRAME_CLASS", "Q_FRAME_TYPE", "Q_TILT_TYPE"])
    def test_boot_only_quadplane_parameters_require_reboot_without_metadata(self, param_name: str) -> None:
        """
        QuadPlane frame and tilt parameters require a reboot even without metadata.

        GIVEN: A QuadPlane parameter that ArduPlane only reads at boot
        WHEN: Its metadata has no RebootRequired flag
        THEN: It still requires a reboot
        """
        assert parameter_requires_reboot(param_name, {param_name: {"RebootRequired": False}})
        assert parameter_requires_reboot(param_name, {})

    @pytest.mark.parametrize("param_name", ["SERIAL0_BAUD", "SERIAL2_BAUD", "SERIAL9_BAUD"])
    def test_serial_baud_rates_always_require_a_reboot(self, param_name: str) -> None:
        """
        Serial port baud rates require a reboot even without metadata.

        GIVEN: A baud rate that the firmware only applies when it opens the port at boot
        WHEN: Its metadata has no RebootRequired flag
        THEN: It still requires a reboot
        """
        assert parameter_requires_reboot(param_name, {param_name: {"RebootRequired": False}})
        assert parameter_requires_reboot(param_name, {})

    @pytest.mark.parametrize(
        ("protocol", "expected"),
        [
            *((protocol, True) for protocol in (3.0, 4.0, 7.0, 8.0, 10.0, 14.0, 15.0, 16.0)),
            *((protocol, False) for protocol in (-1.0, 1.0, 2.0, 5.0, 23.0, 43.0)),
        ],
    )
    def test_only_protocols_with_a_fixed_rate_have_their_baud_rate_replaced(self, protocol: float, expected: bool) -> None:
        """
        ArduPilot replaces the baud rate at boot only for protocols with a fixed rate.

        GIVEN: A serial port that uses a given protocol
        WHEN: Asking whether the firmware replaces its baud rate at boot
        THEN: Only protocols with a fixed rate say so, and only for the baud rate of that port
        """
        parameters = {"SERIAL5_PROTOCOL": protocol}
        assert firmware_replaces_baud_rate_at_boot("SERIAL5_BAUD", parameters) is expected
        assert not firmware_replaces_baud_rate_at_boot("SERIAL5_PROTOCOL", parameters)
        assert not firmware_replaces_baud_rate_at_boot("SERIAL4_BAUD", parameters)

    def test_system_id_before_ardupilot_4_7_always_requires_a_reboot(self) -> None:
        """
        The system ID used before ArduPilot 4.7 requires a reboot even without metadata.

        GIVEN: SYSID_THISMAV, which ArduCopter and Heli only read at boot
        WHEN: Its metadata has no RebootRequired flag
        THEN: It still requires a reboot
        """
        assert parameter_requires_reboot("SYSID_THISMAV", {"SYSID_THISMAV": {"RebootRequired": False}})
        assert parameter_requires_reboot("SYSID_THISMAV", {})

    def test_metadata_flag_decides_for_other_parameters(self) -> None:
        """
        Other parameters follow their RebootRequired metadata.

        GIVEN: Parameters with and without the RebootRequired flag
        WHEN: Asking whether they require a reboot
        THEN: Only the flagged one does
        """
        doc_dict = {"BATT_MONITOR": {"RebootRequired": True}, "BATT_CAPACITY": {"RebootRequired": False}}
        assert parameter_requires_reboot("BATT_MONITOR", doc_dict)
        assert not parameter_requires_reboot("BATT_CAPACITY", doc_dict)
        assert not parameter_requires_reboot("UNKNOWN_PARAM", doc_dict)


class TestBatteryMonitoring:
    """Test battery monitoring enabled check."""

    def test_monitoring_enabled(self) -> None:
        """
        Test battery monitoring detection when enabled.

        Given BATT_MONITOR is non-zero
        When checking if monitoring is enabled
        Then True is returned.
        """
        assert is_battery_monitoring_enabled({"BATT_MONITOR": 4.0}) is True
        assert is_battery_monitoring_enabled({"BATT_MONITOR": 1.0}) is True

    def test_monitoring_disabled(self) -> None:
        """
        Test battery monitoring detection when disabled.

        Given BATT_MONITOR is zero
        When checking if monitoring is enabled
        Then False is returned.
        """
        assert is_battery_monitoring_enabled({"BATT_MONITOR": 0.0}) is False

    def test_monitoring_missing_parameter(self) -> None:
        """
        Test battery monitoring with missing parameter.

        Given BATT_MONITOR is not in parameters
        When checking if monitoring is enabled
        Then False is returned (default).
        """
        assert is_battery_monitoring_enabled({}) is False


class TestFrameInfo:
    """Test frame information extraction."""

    def test_with_valid_parameters(self) -> None:
        """
        Test frame info extraction with valid parameters.

        Given parameters with frame class and type
        When extracting frame info
        Then correct class and type are returned as integers.
        """
        params = {"FRAME_CLASS": 1.0, "FRAME_TYPE": 3.0}
        frame_class, frame_type = get_frame_info(params)
        assert frame_class == 1
        assert frame_type == 3

    def test_with_default_values(self) -> None:
        """
        Test frame info extraction with missing parameters.

        Given empty parameter dict
        When extracting frame info
        Then default values (1, 1) are returned.
        """
        frame_class, frame_type = get_frame_info({})
        assert frame_class == 1  # Default QUAD
        assert frame_type == 1  # Default X

    def test_vtol_plane_uses_q_frame_class_when_frame_class_absent(self) -> None:
        """
        ArduPlane VTOL frame class is read from Q_FRAME_CLASS when FRAME_CLASS is absent.

        GIVEN: FC parameters with Q_FRAME_CLASS set (ArduPlane VTOL) but no FRAME_CLASS
        WHEN: Extracting frame info
        THEN: Q_FRAME_CLASS value is used as the frame class
        """
        params = {"Q_FRAME_CLASS": 2.0, "Q_FRAME_TYPE": 1.0}
        frame_class, frame_type = get_frame_info(params)
        assert frame_class == 2  # Hexa from Q_FRAME_CLASS
        assert frame_type == 1  # X from Q_FRAME_TYPE

    def test_vtol_plane_uses_q_frame_type_when_frame_type_absent(self) -> None:
        """
        ArduPlane VTOL frame type is read from Q_FRAME_TYPE when FRAME_TYPE is absent.

        GIVEN: FC parameters with Q_FRAME_TYPE set but no FRAME_TYPE
        WHEN: Extracting frame info
        THEN: Q_FRAME_TYPE value is used as the frame type
        """
        params = {"FRAME_CLASS": 1.0, "Q_FRAME_TYPE": 3.0}
        frame_class, frame_type = get_frame_info(params)
        assert frame_class == 1
        assert frame_type == 3  # H from Q_FRAME_TYPE fallback

    def test_frame_class_takes_priority_over_q_frame_class_when_both_present(self) -> None:
        """
        FRAME_CLASS takes precedence over Q_FRAME_CLASS when both are present.

        GIVEN: FC parameters with both FRAME_CLASS and Q_FRAME_CLASS
        WHEN: Extracting frame info
        THEN: FRAME_CLASS is used and Q_FRAME_CLASS is ignored
        """
        params = {"FRAME_CLASS": 3.0, "Q_FRAME_CLASS": 1.0, "FRAME_TYPE": 1.0}
        frame_class, _ = get_frame_info(params)
        assert frame_class == 3  # Octa from FRAME_CLASS, not Quad from Q_FRAME_CLASS

    def test_arduplane_prefers_q_frame_class_when_both_present(self) -> None:
        """
        ArduPlane uses Q_FRAME_CLASS when both frame-class parameter namespaces exist.

        GIVEN: ArduPlane parameters containing both FRAME_CLASS and Q_FRAME_CLASS
        WHEN: Extracting frame info for ArduPlane
        THEN: Q_FRAME_CLASS and Q_FRAME_TYPE are preferred
        """
        params = {"FRAME_CLASS": 3.0, "Q_FRAME_CLASS": 2.0, "FRAME_TYPE": 2.0, "Q_FRAME_TYPE": 1.0}
        frame_class, frame_type = get_frame_info(params, "ArduPlane")
        assert frame_class == 2  # Hexa from Q_FRAME_CLASS
        assert frame_type == 1  # X from Q_FRAME_TYPE

    def test_frame_type_takes_priority_over_q_frame_type_when_both_present(self) -> None:
        """
        FRAME_TYPE takes precedence over Q_FRAME_TYPE when both are present.

        GIVEN: FC parameters with both FRAME_TYPE and Q_FRAME_TYPE
        WHEN: Extracting frame info
        THEN: FRAME_TYPE is used and Q_FRAME_TYPE is ignored
        """
        params = {"FRAME_CLASS": 1.0, "FRAME_TYPE": 2.0, "Q_FRAME_TYPE": 5.0}
        _, frame_type = get_frame_info(params)
        assert frame_type == 2  # V from FRAME_TYPE, not A-Tail from Q_FRAME_TYPE

    def test_defaults_to_1_when_all_frame_params_absent(self) -> None:
        """
        Both frame class and type default to 1 when neither standard nor Q parameters exist.

        GIVEN: FC parameters with no FRAME_CLASS, Q_FRAME_CLASS, FRAME_TYPE, or Q_FRAME_TYPE
        WHEN: Extracting frame info
        THEN: Both values default to 1 (Quad, X)
        """
        params = {"BATT_MONITOR": 4.0}
        frame_class, frame_type = get_frame_info(params)
        assert frame_class == 1
        assert frame_type == 1


class TestBatteryVoltageValidation:
    """Test battery voltage validation logic."""

    def test_voltage_in_range(self) -> None:
        """
        Test voltage validation when within range.

        Given voltage between min and max
        When validating
        Then validation passes with no error.
        """
        is_valid, error = validate_battery_voltage(12.6, 10.5, 25.2)
        assert is_valid is True
        assert error is None

    def test_voltage_below_minimum(self) -> None:
        """
        Test voltage validation when below minimum.

        Given voltage below min threshold
        When validating
        Then validation fails with descriptive error.
        """
        is_valid, error = validate_battery_voltage(9.0, 10.5, 25.2)
        assert is_valid is False
        assert error is not None
        assert "below minimum" in error
        assert "9.00" in error
        assert "10.50" in error

    def test_voltage_above_maximum(self) -> None:
        """
        Test voltage validation when above maximum.

        Given voltage above max threshold
        When validating
        Then validation fails with descriptive error.
        """
        is_valid, error = validate_battery_voltage(26.0, 10.5, 25.2)
        assert is_valid is False
        assert error is not None
        assert "above maximum" in error
        assert "26.00" in error
        assert "25.20" in error

    def test_voltage_at_boundaries(self) -> None:
        """
        Test voltage validation at exact boundaries.

        Given voltage exactly at min or max
        When validating
        Then validation passes (boundaries are inclusive).
        """
        assert validate_battery_voltage(10.5, 10.5, 25.2)[0] is True
        assert validate_battery_voltage(25.2, 10.5, 25.2)[0] is True


class TestBatteryTelemetryConversion:
    """Test battery telemetry unit conversions."""

    def test_valid_telemetry(self) -> None:
        """
        Test conversion of valid telemetry values.

        Given millivolts and centiamps
        When converting to standard units
        Then volts and amps are returned.
        """
        voltage, current = convert_battery_telemetry_units(12600, 1050)
        assert voltage == pytest.approx(12.6)
        assert current == pytest.approx(10.5)

    def test_invalid_telemetry(self) -> None:
        """
        Test conversion of invalid telemetry markers (-1).

        Given -1 values (MAVLink "not available" marker)
        When converting
        Then NaN is returned for both.
        """
        voltage, current = convert_battery_telemetry_units(-1, -1)
        assert isnan(voltage)
        assert isnan(current)

    def test_mixed_validity(self) -> None:
        """
        Test conversion with one valid and one invalid value.

        Given valid voltage but invalid current
        When converting
        Then voltage is converted, current is unavailable.
        """
        voltage, current = convert_battery_telemetry_units(11100, -1)
        assert voltage == pytest.approx(11.1)
        assert isnan(current)


class TestThrottleValidation:
    """Test throttle percentage validation."""

    def test_valid_throttle(self) -> None:
        """
        Test validation of valid throttle percentages.

        Given throttle in range 0-100
        When validating
        Then validation passes.
        """
        assert validate_throttle_percentage(0)[0] is True
        assert validate_throttle_percentage(50)[0] is True
        assert validate_throttle_percentage(100)[0] is True

    def test_throttle_below_minimum(self) -> None:
        """
        Test validation of negative throttle.

        Given negative throttle value
        When validating
        Then validation fails with error message.
        """
        is_valid, error = validate_throttle_percentage(-10)
        assert is_valid is False
        assert error is not None
        assert "below minimum" in error

    def test_throttle_above_maximum(self) -> None:
        """
        Test validation of excessive throttle.

        Given throttle above 100
        When validating
        Then validation fails with error message.
        """
        is_valid, error = validate_throttle_percentage(150)
        assert is_valid is False
        assert error is not None
        assert "above maximum" in error


class TestMotorTestDurationValidation:
    """Test motor test duration validation."""

    def test_valid_duration(self) -> None:
        """
        Test validation of valid test durations.

        Given duration in safe range (1-30 seconds)
        When validating
        Then validation passes.
        """
        assert validate_motor_test_duration(1)[0] is True
        assert validate_motor_test_duration(5)[0] is True
        assert validate_motor_test_duration(30)[0] is True

    def test_duration_too_short(self) -> None:
        """
        Test validation of too-short duration.

        Given duration of 0 seconds
        When validating
        Then validation fails.
        """
        is_valid, error = validate_motor_test_duration(0)
        assert is_valid is False
        assert error is not None
        assert "too short" in error

    def test_duration_too_long(self) -> None:
        """
        Test validation of excessive duration.

        Given duration above 30 seconds
        When validating
        Then validation fails.
        """
        is_valid, error = validate_motor_test_duration(35)
        assert is_valid is False
        assert error is not None
        assert "too long" in error


class TestMotorSequenceNumber:
    """Test motor sequence number calculation."""

    def test_zero_based_index(self) -> None:
        """
        Test conversion from 0-based index.

        Given 0-based motor index
        When calculating sequence number
        Then 1-based sequence is returned.
        """
        assert calculate_motor_sequence_number(0, zero_based=True) == 1
        assert calculate_motor_sequence_number(3, zero_based=True) == 4

    def test_one_based_index(self) -> None:
        """
        Test passthrough of 1-based index.

        Given already 1-based motor index
        When calculating sequence number
        Then same number is returned.
        """
        assert calculate_motor_sequence_number(1, zero_based=False) == 1
        assert calculate_motor_sequence_number(4, zero_based=False) == 4


@pytest.mark.parametrize(
    ("parameter_name", "battery_id"), [("BATT_MONITOR", 0), ("BATT2_MONITOR", 1), ("BATTA_MONITOR", 9), ("BATTG_MONITOR", 15)]
)
def test_enabled_battery_ids_follow_ardupilot_parameter_groups(parameter_name: str, battery_id: int) -> None:
    """Given any supported monitor group, its zero-based ID is enabled independently of battery 1."""
    assert get_enabled_battery_ids({parameter_name: 4}) == [battery_id]


@pytest.mark.parametrize(
    ("parameters", "expected"),
    [
        ({}, (1, 1)),
        ({"FRAME_CLASS": 3.0, "FRAME_TYPE": 4.0}, (3, 4)),
        ({"Q_FRAME_CLASS": 2.0, "FRAME_TYPE": 4.0}, (2, 4)),
        ({"FRAME_CLASS": 3.0, "Q_FRAME_TYPE": 5.0}, (3, 5)),
    ],
)
def test_plane_frame_info_falls_back_independently_for_missing_q_parameters(
    parameters: dict[str, float], expected: tuple[int, int]
) -> None:
    """
    Plane frame information remains usable when Q parameters are missing.

    GIVEN: Plane parameters with either or both Q frame settings absent
    WHEN: Frame information is requested
    THEN: Each missing setting falls back to its standard setting or the default.
    """
    assert get_frame_info(parameters, "ArduPlane") == expected


def test_motor_testing_rejects_the_first_throttle_above_the_limit() -> None:
    """
    Motor testing rejects even a one-percent throttle excess.

    GIVEN: A throttle request of 101 percent
    WHEN: The request is validated
    THEN: It is rejected with guidance about the maximum.
    """
    valid, error = validate_throttle_percentage(101)
    assert valid is False
    assert error is not None
    assert "above maximum (100)" in error


def test_motor_testing_rejects_the_first_duration_above_the_limit() -> None:
    """
    Motor testing rejects a duration one second above the safety limit.

    GIVEN: A motor test requested for 31 seconds
    WHEN: The duration is validated
    THEN: It is rejected with guidance about the 30-second maximum.
    """
    valid, error = validate_motor_test_duration(31)
    assert valid is False
    assert error is not None
    assert "too long (maximum: 30 seconds)" in error


def test_motor_sequence_defaults_to_converting_a_zero_based_index() -> None:
    """
    The default sequence conversion addresses the first motor as motor one.

    GIVEN: The first motor's zero-based index
    WHEN: Its sequence number is requested without an indexing override
    THEN: The MAVLink sequence number is one.
    """
    assert calculate_motor_sequence_number(0) == 1
