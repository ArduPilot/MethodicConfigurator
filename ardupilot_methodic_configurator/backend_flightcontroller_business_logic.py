"""
Pure business logic functions for flight controller operations.

This module contains stateless, side-effect-free functions that implement business rules
and calculations. These functions are easily testable without needing hardware or mocks.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2024-2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

import re
from collections.abc import Mapping, Sequence
from math import nan
from typing import Any

# ArduPlane reads these three Q_ parameters only at boot (QuadPlane::setup() and Tiltrotor::setup()).
# ArduCopter and Heli before 4.7 read SYSID_THISMAV only at boot.
# The parameter metadata has no RebootRequired flag for any of them.
REBOOT_REQUIRED_WITHOUT_METADATA: frozenset[str] = frozenset({"Q_FRAME_CLASS", "Q_FRAME_TYPE", "Q_TILT_TYPE", "SYSID_THISMAV"})

# ArduPilot opens the serial ports at boot, so a new baud rate has no effect until then,
# but the parameter metadata has no RebootRequired flag for it.
_SERIAL_BAUD_PARAMETER = re.compile(r"SERIAL\d_BAUD")

# For these SERIALx_PROTOCOL values ArduPilot replaces SERIALx_BAUD at boot with a fixed rate: FrSky D, FrSky SPort,
# AlexMos, Gimbal, FrSky SPort Passthrough, Volz, SBUS output and ESC telemetry (AP_SerialManager::init() and drivers).
_PROTOCOLS_WITH_FIXED_BAUD: frozenset[int] = frozenset({3, 4, 7, 8, 10, 14, 15, 16})


def is_serial_baud_parameter(param_name: str) -> bool:
    """
    Tell whether a parameter sets the baud rate of a serial port.

    Args:
        param_name: ArduPilot parameter name

    Returns:
        bool: True for SERIALx_BAUD

    Examples:
        >>> is_serial_baud_parameter("SERIAL2_BAUD")
        True

        >>> is_serial_baud_parameter("SERIAL2_PROTOCOL")
        False

    """
    return _SERIAL_BAUD_PARAMETER.fullmatch(param_name) is not None


def firmware_replaces_baud_rate_at_boot(param_name: str, parameters: Mapping[str, float]) -> bool:
    """
    Tell whether ArduPilot replaces a serial port's baud rate at boot, because its protocol has a fixed rate.

    Args:
        param_name: ArduPilot parameter name
        parameters: Flight controller parameter values, used to look up the protocol of the port

    Returns:
        bool: True if it is a SERIALx_BAUD parameter and the protocol of that port has a fixed baud rate

    Examples:
        >>> firmware_replaces_baud_rate_at_boot("SERIAL5_BAUD", {"SERIAL5_PROTOCOL": 16.0})
        True

        >>> firmware_replaces_baud_rate_at_boot("SERIAL2_BAUD", {"SERIAL2_PROTOCOL": 2.0})
        False

        >>> firmware_replaces_baud_rate_at_boot("SERIAL2_BAUD", {})
        False

    """
    if not is_serial_baud_parameter(param_name):
        return False
    return parameters.get(param_name.replace("_BAUD", "_PROTOCOL")) in _PROTOCOLS_WITH_FIXED_BAUD


def parameter_requires_reboot(param_name: str, doc_dict: Mapping[str, Mapping[str, Any]]) -> bool:
    """
    Tell whether a changed parameter only takes effect after a flight controller reboot.

    Args:
        param_name: ArduPilot parameter name
        doc_dict: Parameter metadata, keyed by parameter name

    Returns:
        bool: True if the metadata flags it as RebootRequired, or it is known to be read only at boot

    Examples:
        >>> parameter_requires_reboot("Q_FRAME_CLASS", {})
        True

        >>> parameter_requires_reboot("SERIAL2_BAUD", {})
        True

        >>> parameter_requires_reboot("BATT_MONITOR", {"BATT_MONITOR": {"RebootRequired": True}})
        True

        >>> parameter_requires_reboot("BATT_CAPACITY", {})
        False

    """
    if param_name in REBOOT_REQUIRED_WITHOUT_METADATA or is_serial_baud_parameter(param_name):
        return True
    return bool(doc_dict.get(param_name, {}).get("RebootRequired", False))


def vehicle_parameter_name(param_name: str, vehicle_type: str = "") -> str:
    """
    Translate an ArduCopter multicopter parameter name into the vehicle-specific name.

    ArduPlane QuadPlanes store their multicopter frame and motor parameters in the Q_ group,
    so FRAME_CLASS becomes Q_FRAME_CLASS and MOT_* becomes Q_M_*.

    Args:
        param_name: ArduCopter parameter name (e.g. "FRAME_CLASS", "MOT_SPIN_ARM")
        vehicle_type: ArduPilot vehicle type (e.g. "ArduCopter", "ArduPlane")

    Returns:
        str: The parameter name used by that vehicle type

    Examples:
        >>> vehicle_parameter_name("MOT_SPIN_ARM", "ArduPlane")
        'Q_M_SPIN_ARM'

        >>> vehicle_parameter_name("FRAME_CLASS", "ArduPlane")
        'Q_FRAME_CLASS'

        >>> vehicle_parameter_name("MOT_SPIN_ARM", "ArduCopter")
        'MOT_SPIN_ARM'

    """
    if vehicle_type != "ArduPlane":
        return param_name
    if param_name in {"FRAME_CLASS", "FRAME_TYPE"}:
        return f"Q_{param_name}"
    if param_name.startswith("MOT_"):
        return f"Q_M_{param_name.removeprefix('MOT_')}"
    return param_name


def calculate_voltage_thresholds(fc_parameters: dict[str, float], vehicle_type: str = "") -> tuple[float, float]:
    """
    Calculate battery voltage thresholds for motor testing safety.

    This is a pure function that extracts the minimum and maximum voltage thresholds
    from flight controller parameters.

    Args:
        fc_parameters: Dictionary of flight controller parameters
        vehicle_type: ArduPilot vehicle type. ArduPlane uses Q_M_BAT_VOLT_MAX instead of MOT_BAT_VOLT_MAX.

    Returns:
        tuple[float, float]: (min_voltage, max_voltage) for safe motor testing

    Examples:
        >>> params = {"BATT_ARM_VOLT": 10.5, "MOT_BAT_VOLT_MAX": 25.2}
        >>> calculate_voltage_thresholds(params)
        (10.5, 25.2)

        >>> calculate_voltage_thresholds({})
        (0.0, 0.0)

    """
    min_voltage = fc_parameters.get("BATT_ARM_VOLT", 0.0)
    max_voltage = fc_parameters.get(vehicle_parameter_name("MOT_BAT_VOLT_MAX", vehicle_type), 0.0)
    return (min_voltage, max_voltage)


def get_battery_parameter_prefix(battery_id: int) -> str:
    """Map zero-based MAVLink IDs to ArduPilot's BATT, BATT2 ... BATTA ... BATTG groups."""
    return "BATT" if battery_id == 0 else f"BATT{'23456789ABCDEFG'[battery_id - 1]}"


def get_enabled_battery_ids(fc_parameters: dict[str, float]) -> list[int]:
    """Return zero-based IDs of configured, enabled ArduPilot battery monitors."""
    return [
        battery_id
        for battery_id in range(16)
        if fc_parameters.get(f"{get_battery_parameter_prefix(battery_id)}_MONITOR", 0) != 0
    ]


def is_battery_monitoring_enabled(fc_parameters: dict[str, float]) -> bool:
    """
    Check if battery monitoring is enabled in flight controller parameters.

    Args:
        fc_parameters: Dictionary of flight controller parameters

    Returns:
        bool: True if any battery monitor is enabled, False otherwise

    Examples:
        >>> is_battery_monitoring_enabled({"BATT_MONITOR": 4.0})
        True

        >>> is_battery_monitoring_enabled({"BATT_MONITOR": 0.0})
        False

        >>> is_battery_monitoring_enabled({})
        False

    """
    return bool(get_enabled_battery_ids(fc_parameters))


def get_frame_info(fc_parameters: dict[str, float], vehicle_type: str = "") -> tuple[int, int]:
    """
    Extract frame class and frame type from flight controller parameters.

    Args:
        fc_parameters: Dictionary of flight controller parameters
        vehicle_type: ArduPilot vehicle type. ArduPlane uses the Q_ frame
            parameters and therefore prefers Q_FRAME_CLASS/Q_FRAME_TYPE.

    Returns:
        tuple[int, int]: (frame_class, frame_type)
            frame_class: Frame class (default: 1 = QUAD)
            frame_type: Frame type (default: 1 = X)

    Examples:
        >>> get_frame_info({"FRAME_CLASS": 1.0, "FRAME_TYPE": 3.0})
        (1, 3)

        >>> get_frame_info({})
        (1, 1)

    """
    if vehicle_type == "ArduPlane":
        frame_class = int(fc_parameters.get("Q_FRAME_CLASS", fc_parameters.get("FRAME_CLASS", 1)))
        frame_type = int(fc_parameters.get("Q_FRAME_TYPE", fc_parameters.get("FRAME_TYPE", 1)))
    else:
        frame_class = int(fc_parameters.get("FRAME_CLASS", fc_parameters.get("Q_FRAME_CLASS", 1)))
        frame_type = int(fc_parameters.get("FRAME_TYPE", fc_parameters.get("Q_FRAME_TYPE", 1)))
    return (frame_class, frame_type)


def validate_battery_voltage(
    voltage: float,
    min_voltage: float,
    max_voltage: float,
) -> tuple[bool, str | None]:
    """
    Validate if battery voltage is within safe operating range for motor testing.

    Args:
        voltage: Current battery voltage in volts
        min_voltage: Minimum safe voltage (BATT_ARM_VOLT)
        max_voltage: Maximum safe voltage (MOT_BAT_VOLT_MAX)

    Returns:
        tuple[bool, Optional[str]]: (is_valid, error_message)
            is_valid: True if voltage is within safe range
            error_message: None if valid, descriptive error message if invalid

    Examples:
        >>> validate_battery_voltage(12.6, 10.5, 25.2)
        (True, None)

        >>> validate_battery_voltage(9.0, 10.5, 25.2)
        (False, 'Battery voltage 9.00V is below minimum safe voltage 10.50V')

        >>> validate_battery_voltage(26.0, 10.5, 25.2)
        (False, 'Battery voltage 26.00V is above maximum safe voltage 25.20V')

    """
    if voltage < min_voltage:
        return False, f"Battery voltage {voltage:.2f}V is below minimum safe voltage {min_voltage:.2f}V"
    if voltage > max_voltage:
        return False, f"Battery voltage {voltage:.2f}V is above maximum safe voltage {max_voltage:.2f}V"
    return True, None


def convert_battery_telemetry_units(
    voltage_millivolts: int,
    current_centiamps: int,
) -> tuple[float, float]:
    """
    Convert battery telemetry from MAVLink units to standard units.

    Args:
        voltage_millivolts: Summed pack voltage in millivolts, or -1 if unavailable
        current_centiamps: Battery current in centiamps (MAVLink BATTERY_STATUS.current_battery)

    Returns:
        tuple[float, float]: (voltage_volts, current_amps)
            voltage_volts: Voltage in volts
            current_amps: Current in amperes

    Examples:
        >>> convert_battery_telemetry_units(12600, 1050)
        (12.6, 10.5)

        >>> convert_battery_telemetry_units(-1, -1)  # Invalid/unavailable readings
        (nan, nan)

    """
    voltage = voltage_millivolts / 1000.0 if voltage_millivolts != -1 else nan
    current = current_centiamps / 100.0 if current_centiamps != -1 else nan
    return (voltage, current)


def battery_status_millivolts(voltages: Sequence[int], voltages_ext: Sequence[int] = ()) -> int:
    """
    Sum the cell voltages of a MAVLink BATTERY_STATUS message into a pack voltage.

    Args:
        voltages: BATTERY_STATUS.voltages in millivolts, 65535 for unused cells
        voltages_ext: BATTERY_STATUS.voltages_ext in millivolts, 0 or 65535 for unused cells

    Returns:
        int: Pack voltage in millivolts, or -1 if the first cell is unknown

    Examples:
        >>> battery_status_millivolts([12600] + [65535] * 9)
        12600

        >>> battery_status_millivolts([65535] * 10)
        -1

    """
    if voltages[0] == 65535:
        return -1
    return sum(value for value in voltages if value != 65535) + sum(value for value in voltages_ext if value not in (0, 65535))


def validate_throttle_percentage(throttle_percent: int) -> tuple[bool, str | None]:
    """
    Validate throttle percentage is within safe range for motor testing.

    Args:
        throttle_percent: Throttle percentage (0-100)

    Returns:
        tuple[bool, Optional[str]]: (is_valid, error_message)
            is_valid: True if throttle is valid
            error_message: None if valid, descriptive error message if invalid

    Examples:
        >>> validate_throttle_percentage(50)
        (True, None)

        >>> validate_throttle_percentage(0)
        (True, None)

        >>> validate_throttle_percentage(-10)
        (False, 'Throttle percentage -10 is below minimum (0)')

        >>> validate_throttle_percentage(150)
        (False, 'Throttle percentage 150 is above maximum (100)')

    """
    if throttle_percent < 0:
        return False, f"Throttle percentage {throttle_percent} is below minimum (0)"
    if throttle_percent > 100:
        return False, f"Throttle percentage {throttle_percent} is above maximum (100)"
    return True, None


def validate_motor_test_duration(timeout_seconds: int) -> tuple[bool, str | None]:
    """
    Validate motor test duration is within safe limits.

    Args:
        timeout_seconds: Test duration in seconds

    Returns:
        tuple[bool, Optional[str]]: (is_valid, error_message)
            is_valid: True if duration is valid
            error_message: None if valid, descriptive error message if invalid

    Examples:
        >>> validate_motor_test_duration(5)
        (True, None)

        >>> validate_motor_test_duration(0)
        (False, 'Motor test duration 0 seconds is too short (minimum: 1 second)')

        >>> validate_motor_test_duration(35)
        (False, 'Motor test duration 35 seconds is too long (maximum: 30 seconds)')

    """
    min_duration = 1
    max_duration = 30

    if timeout_seconds < min_duration:
        return False, f"Motor test duration {timeout_seconds} seconds is too short (minimum: {min_duration} second)"
    if timeout_seconds > max_duration:
        return False, f"Motor test duration {timeout_seconds} seconds is too long (maximum: {max_duration} seconds)"
    return True, None


def calculate_motor_sequence_number(motor_index: int, zero_based: bool = True) -> int:
    """
    Calculate MAVLink motor sequence number from motor index.

    ArduPilot motor test command uses 1-based sequence numbers,
    but motor indices are often 0-based in user interfaces.

    Args:
        motor_index: Motor index (0-based or 1-based depending on zero_based parameter)
        zero_based: If True, motor_index is 0-based; if False, motor_index is already 1-based

    Returns:
        int: MAVLink motor sequence number (1-based)

    Examples:
        >>> calculate_motor_sequence_number(0, zero_based=True)
        1

        >>> calculate_motor_sequence_number(3, zero_based=True)
        4

        >>> calculate_motor_sequence_number(1, zero_based=False)
        1

    """
    return motor_index + 1 if zero_based else motor_index
