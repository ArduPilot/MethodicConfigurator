"""
Flight controller command execution and status queries.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2024-2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

import re
from collections.abc import Callable
from contextlib import nullcontext
from dataclasses import dataclass, field
from logging import debug as logging_debug
from logging import error as logging_error
from logging import info as logging_info
from time import sleep as time_sleep
from time import time as time_time
from typing import TYPE_CHECKING, Any, ClassVar, Literal, TypedDict, cast

import serial
from pymavlink import mavutil

from ardupilot_methodic_configurator import _
from ardupilot_methodic_configurator.backend_flightcontroller_business_logic import (
    battery_status_millivolts,
    calculate_voltage_thresholds,
    convert_battery_telemetry_units,
    get_enabled_battery_ids,
    get_frame_info,
    is_battery_monitoring_enabled,
)
from ardupilot_methodic_configurator.backend_flightcontroller_protocols import (
    FlightControllerConnectionProtocol,
    FlightControllerParamsProtocol,
    MavlinkConnection,
)
from ardupilot_methodic_configurator.data_model_fc_diagnostics import (
    StatusTextAssembler,
    decode_status_text,
    message_source,
)
from ardupilot_methodic_configurator.data_model_firmware_upload import FirmwareBootloaderEntryUnconfirmedError
from ardupilot_methodic_configurator.data_model_flightcontroller_info import (
    autopilot_request_target,
    selected_autopilot_source,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

# pymavlink initializes this dialect module dynamically and types it as optional.
mavlink = cast("Any", mavutil.mavlink)

# pylint: disable=too-many-lines


class CompassCalibrationUpdate(TypedDict, total=False):
    """Normalized compass calibration telemetry payload."""

    type: Literal["PROGRESS", "REPORT", "STATUS_TEXT"]
    compass_id: int | None
    status: int
    completion_pct: int | float
    direction_x: int | float
    direction_y: int | float
    direction_z: int | float
    fitness: int | float
    saved: bool
    text: str


@dataclass(frozen=True, slots=True)
class _CommandAckFailure:
    """Terminal command result retained while queued STATUSTEXT is collected."""

    result: int
    error_message: str
    grace_deadline: float


@dataclass(slots=True)
class _LevelCalibrationState:
    """Mutable retry/ACK state for a non-blocking level-calibration exchange."""

    active: bool = False
    retry_count: int = 0
    ack_deadline: float | None = None
    retry_at: float | None = None
    failure: _CommandAckFailure | None = None
    status_texts: list[str] = field(default_factory=list)


class FlightControllerCommands:  # pylint: disable=too-many-public-methods
    """
    Handles MAVLink command execution and status queries.

    This class manages all command-related operations:
    - Motor testing (individual, all, sequence)
    - Battery status monitoring
    - Frame information retrieval
    - Command acknowledgment handling

    Note: Commands manager queries params_manager for parameter values
    rather than caching references, ensuring fresh data.
    """

    # Command timeout constants
    COMMAND_ACK_TIMEOUT: ClassVar[float] = 5.0
    COMMAND_ACK_STATUS_TEXT_GRACE: ClassVar[float] = 0.5
    COMMAND_ACK_TIMEOUT_BATTERY: ClassVar[float] = 0.8
    COMMAND_ACK_TIMEOUT_MESSAGE_INTERVAL: ClassVar[float] = 0.8
    MOTOR_TEST_COMMAND_DELAY: ClassVar[float] = 0.01
    BATTERY_STATUS_TIMEOUT: ClassVar[float] = 1.5
    BATTERY_STATUS_CACHE_TIME: ClassVar[float] = 3.0
    BATTERY_STATUS_REQUEST_ATTEMPTS: ClassVar[int] = 3
    BATTERY_STATUS_REQUEST_DELAY: ClassVar[float] = 0.3
    BATTERY_STATUS_ACTIVATION_WAIT: ClassVar[float] = 1.0
    SIMPLE_ACCEL_CALIBRATION_ACK_TIMEOUT: ClassVar[float] = 30.0
    LEVEL_CALIBRATION_RETRY_DELAY: ClassVar[float] = 5.0
    LEVEL_CALIBRATION_LATE_ACK_GUARD: ClassVar[float] = 5.0
    LEVEL_CALIBRATION_MAX_RETRIES: ClassVar[int] = 9
    LEVEL_CALIBRATION_ACK_TIMEOUT: ClassVar[float] = 45.0

    def __init__(
        self,
        params_manager: FlightControllerParamsProtocol | None = None,
        connection_manager: FlightControllerConnectionProtocol | None = None,
    ) -> None:
        """
        Initialize the command manager.

        Args:
            params_manager: Parameters manager to query for parameter values (recommended)
            connection_manager: Connection manager to get master from (recommended)

        """
        if params_manager is None:
            msg = "params_manager is required"
            raise ValueError(msg)
        if connection_manager is None:
            msg = "connection_manager is required"
            raise ValueError(msg)
        self._params_manager: FlightControllerParamsProtocol = params_manager
        self._connection_manager: FlightControllerConnectionProtocol = connection_manager
        self._battery_status_session: tuple[MavlinkConnection | None, tuple[int, int] | None] = (None, None)
        self._last_battery_statuses: dict[int, tuple[float, float, float]] = {}
        self._last_accel_cal_vehicle_pos: int | None = None
        self._level_calibration = _LevelCalibrationState()
        self._abandoned_level_deadline: float | None = None

    @property
    def master(self) -> MavlinkConnection | None:
        """Get master connection - delegates to connection manager."""
        return self._connection_manager.master

    def send_command_and_wait_ack(  # noqa: PLR0913  # pylint: disable=too-many-arguments,too-many-positional-arguments
        self,
        command: int,
        param1: float = 0,
        param2: float = 0,
        param3: float = 0,
        param4: float = 0,
        param5: float = 0,
        param6: float = 0,
        param7: float = 0,
        timeout: float = 5.0,
        *,
        target: tuple[int, int] | None = None,
    ) -> tuple[bool, str]:
        """
        Send a MAVLink command and wait for acknowledgment.

        Args:
            command: The MAVLink command ID
            param1: Command parameter 1
            param2: Command parameter 2
            param3: Command parameter 3
            param4: Command parameter 4
            param5: Command parameter 5
            param6: Command parameter 6
            param7: Command parameter 7
            timeout: Timeout in seconds to wait for acknowledgment
            target: Optional destination and expected acknowledgment source

        Returns:
            tuple[bool, str]: (success, error_message) - success is True if command was acknowledged successfully,
                             error_message is empty string on success or contains error description on failure

        """
        master = self.master
        if (
            target is None
            and master is not None
            and command in (mavlink.MAV_CMD_PREFLIGHT_STORAGE, mavlink.MAV_CMD_DO_MOTOR_TEST)
        ):
            target = self._autopilot_target(master)
        if target is not None and (not isinstance(target[0], int) or target[0] <= 0):
            return False, _("Unable to identify flight controller for command")
        success, error_msg, _result_code = self._send_command_and_wait_ack_with_result(
            command,
            param1=param1,
            param2=param2,
            param3=param3,
            param4=param4,
            param5=param5,
            param6=param6,
            param7=param7,
            timeout=timeout,
            ack_source=target,
        )
        return success, error_msg

    def _send_command_and_wait_ack_with_result(  # pylint: disable=too-many-arguments,too-many-positional-arguments,too-many-locals,too-many-branches,too-many-return-statements,too-many-statements  # noqa: PLR0913, PLR0915, PLR0911
        self,
        command: int,
        param1: float = 0,
        param2: float = 0,
        param3: float = 0,
        param4: float = 0,
        param5: float = 0,
        param6: float = 0,
        param7: float = 0,
        timeout: float = 5.0,
        *,
        capture_status_text: bool = False,
        start_confirmation: tuple[str, Callable[[object], bool]] | None = None,
        allow_reboot_serial_disconnect: bool = False,
        ack_source: tuple[int, int] | None = None,
    ) -> tuple[bool, str, int | None]:
        """Send a command and also return its MAV_RESULT for behavior-specific decisions."""
        master = self.master
        if master is None:
            error_msg = _("No flight controller connection available for command")
            logging_debug(error_msg)
            return False, error_msg, None

        ack_source = ack_source or self._selected_command_target()
        command_sent = False
        try:
            message_types = self._prepare_command_receive(capture_status_text, start_confirmation)
            status_assembler = StatusTextAssembler()
            start_confirmed = False
            self._write_command_long(
                master,
                command,
                (param1, param2, param3, param4, param5, param6, param7),
                verify_serial_write=allow_reboot_serial_disconnect,
                target=ack_source,
            )
            command_sent = True

            # Wait for acknowledgment, retaining the receive window briefly after a
            # failed ACK because ArduPilot queues STATUSTEXT separately.
            start_time = time_time()
            status_texts: list[str] = []
            failure: _CommandAckFailure | None = None
            while True:
                now = time_time()
                if failure is not None and now >= failure.grace_deadline:
                    error_msg = self._command_error_with_status(failure.error_message, status_texts)
                    logging_error(error_msg)
                    return False, error_msg, failure.result
                if failure is None and now - start_time >= timeout:
                    break
                msg = master.recv_match(  # pyright: ignore[reportAttributeAccessIssue]
                    type=message_types,
                    blocking=False,
                )
                if msg is None:
                    time_sleep(0.1)  # Sleep briefly to reduce CPU usage
                    continue
                if not self._matches_autopilot(msg, ack_source):
                    continue
                get_message_type = getattr(msg, "get_type", None)
                message_type = get_message_type() if callable(get_message_type) else None
                if start_confirmation is not None and message_type == start_confirmation[0]:
                    if failure is None and start_confirmation[1](msg):
                        start_confirmed = True
                    continue
                if message_type == "STATUSTEXT":
                    status_text = status_assembler.assemble(msg)
                    if status_text and capture_status_text:
                        status_texts.append(status_text)
                    continue
                if failure is None and getattr(msg, "command", None) == command and self._ack_targets_gcs(msg, master):
                    # Map result codes to error messages
                    result_messages = {
                        mavlink.MAV_RESULT_ACCEPTED: ("", True),
                        mavlink.MAV_RESULT_TEMPORARILY_REJECTED: (_("Command temporarily rejected"), False),
                        mavlink.MAV_RESULT_DENIED: (_("Command denied"), False),
                        mavlink.MAV_RESULT_UNSUPPORTED: (_("Command unsupported"), False),
                        mavlink.MAV_RESULT_FAILED: (_("Command failed"), False),
                    }

                    if msg.result in result_messages:
                        error_msg, success = result_messages[msg.result]
                        if success:
                            return True, error_msg, int(msg.result)
                        if not capture_status_text:
                            logging_error(error_msg)
                            return False, error_msg, int(msg.result)
                        failure = _CommandAckFailure(
                            result=int(msg.result),
                            error_message=error_msg,
                            grace_deadline=time_time() + self.COMMAND_ACK_STATUS_TEXT_GRACE,
                        )
                        continue

                    if msg.result == mavlink.MAV_RESULT_IN_PROGRESS:
                        # Command is still in progress, continue waiting
                        if msg.progress is not None and msg.progress > 0:
                            logging_debug(_("Command in progress: %(progress)d%%"), {"progress": msg.progress})
                        continue

                    # Unknown result code
                    error_msg = _("Command acknowledgment with unknown result: %(result)d") % {"result": msg.result}
                    if not capture_status_text:
                        logging_error(error_msg)
                        return False, error_msg, int(msg.result)
                    failure = _CommandAckFailure(
                        result=int(msg.result),
                        error_message=error_msg,
                        grace_deadline=time_time() + self.COMMAND_ACK_STATUS_TEXT_GRACE,
                    )
                    continue

                time_sleep(0.1)  # Pause after an unrelated acknowledgment.

            # Timeout occurred
            if start_confirmed:
                logging_debug("Command start confirmed by telemetry after acknowledgment timeout")
                return True, "", mavlink.MAV_RESULT_ACCEPTED
            error_msg = _("Command acknowledgment timeout after %(timeout).1f seconds") % {"timeout": timeout}
            error_msg = self._command_error_with_status(error_msg, status_texts)
            logging_debug(error_msg)
            return False, error_msg, None
        except Exception as e:  # pylint: disable=broad-exception-caught
            if allow_reboot_serial_disconnect and command_sent and isinstance(e, serial.SerialException):
                msg = _("Serial connection lost after sending the bootloader reboot request: {error}").format(error=e)
                raise FirmwareBootloaderEntryUnconfirmedError(msg) from e
            error_msg = _("Failed to send command: %(error)s") % {"error": str(e)}
            logging_debug(error_msg)
            return False, error_msg, None

    def _selected_command_target(self) -> tuple[int, int] | None:
        """Bind replies to the selected heartbeat once discovery has identified the autopilot."""
        info = getattr(self._connection_manager, "info", None)
        system_id = getattr(info, "system_id", None)
        if self.master is None or not isinstance(system_id, str):
            return None
        target = self._autopilot_target(self.master)
        return target if isinstance(target[0], int) and target[0] > 0 else None

    @staticmethod
    def _matches_autopilot(message: object, target: tuple[int, int] | None) -> bool:
        if target is None:
            return True
        source = message_source(message)
        return source is not None and source[0] == target[0] and (target[1] == 0 or source[1] == target[1])

    @staticmethod
    def _ack_targets_gcs(message: object, master: MavlinkConnection) -> bool:
        """Accept legacy ACKs with absent or zero destination fields."""
        for target_field, source_field in (
            ("target_system", "srcSystem"),
            ("target_component", "srcComponent"),
        ):
            target_id = getattr(message, target_field, 0)
            if isinstance(target_id, int) and target_id != 0 and target_id != getattr(master.mav, source_field):
                return False
        return True

    @staticmethod
    def _write_command_long(
        master: MavlinkConnection,
        command: int,
        params: tuple[float, float, float, float, float, float, float],
        *,
        verify_serial_write: bool,
        target: tuple[int, int] | None = None,
    ) -> None:
        """Send COMMAND_LONG and optionally surface a write failure swallowed by pymavlink."""
        serial_master = master if verify_serial_write and isinstance(master, mavutil.mavserial) else None
        send_lock = getattr(master.mav, "amc_send_lock", None) if serial_master is not None else None
        with send_lock if send_lock is not None else nullcontext():
            autoreconnect = False
            if serial_master is not None:
                # An automatic reopen would clear portdead even though the command write failed.
                autoreconnect = serial_master.autoreconnect
                serial_master.autoreconnect = False
                # A successful write does not clear a failure recorded by an earlier write.
                serial_master.portdead = False
            try:
                master.mav.command_long_send(  # pyright: ignore[reportAttributeAccessIssue]
                    *(
                        target if target is not None else (master.target_system, master.target_component)  # pyright: ignore[reportAttributeAccessIssue]
                    ),
                    command,
                    0,  # confirmation
                    *params,
                )
                if serial_master is not None and serial_master.portdead:
                    msg = _("Serial port write failed")
                    raise serial.SerialException(msg)
            finally:
                if serial_master is not None:
                    serial_master.autoreconnect = autoreconnect

    @staticmethod
    def _command_error_with_status(error_msg: str, status_texts: list[str]) -> str:
        """Preserve received controller diagnostics for rejected commands and missing ACKs."""
        return f"{error_msg}: {'; '.join(status_texts)}" if status_texts else error_msg

    @staticmethod
    def _extract_status_text(msg: object) -> str:
        """Decode and normalize a MAVLink STATUSTEXT payload."""
        return decode_status_text(msg)

    def _prepare_command_receive(
        self, capture_status_text: bool, start_confirmation: tuple[str, Callable[[object], bool]] | None
    ) -> str | list[str]:
        """Choose the response filter once, draining old replies before a telemetry-confirmed start."""
        message_types = ["COMMAND_ACK"]
        if capture_status_text:
            message_types.append("STATUSTEXT")
        if start_confirmation is not None and self.master is not None:
            message_types.append(start_confirmation[0])
            for _packet in range(1000):
                response = self.master.recv_match(  # pyright: ignore[reportAttributeAccessIssue]
                    type=message_types, blocking=False
                )
                if response is None:
                    break
        return message_types if len(message_types) > 1 else message_types[0]

    def _compass_calibration_started(self, message: object) -> bool:
        """Only active calibration telemetry from the selected controller can confirm startup."""
        master = self.master
        if master is None:
            return False
        target = self._autopilot_target(master)
        if not isinstance(target[0], int) or target[0] <= 0 or not self._matches_autopilot(message, target):
            return False
        return getattr(message, "cal_status", None) in (
            mavlink.MAG_CAL_WAITING_TO_START,
            mavlink.MAG_CAL_RUNNING_STEP_ONE,
            mavlink.MAG_CAL_RUNNING_STEP_TWO,
        )

    def reboot_to_bootloader(self) -> tuple[bool, str]:
        """Request bootloader entry, distinguishing serial loss after the command was sent."""
        success, error_message, _result = self._send_command_and_wait_ack_with_result(
            mavlink.MAV_CMD_PREFLIGHT_REBOOT_SHUTDOWN,
            param1=3,
            timeout=self.COMMAND_ACK_TIMEOUT,
            allow_reboot_serial_disconnect=True,
        )
        return success, error_message

    def reset_all_parameters_to_default(self, *, target: tuple[int, int] | None = None) -> tuple[bool, str]:
        """
        Reset all parameters to their factory default values.

        This function sends a MAV_CMD_PREFLIGHT_STORAGE command to reset all parameters
        to their factory defaults and waits for acknowledgment from the flight controller.
        The flight controller will need to be rebooted after this operation to apply the changes.

        Args:
            target: Optional destination to reuse for the reboot.

        Returns:
            tuple[bool, str]: (success, error_message) - success is True if command was acknowledged successfully,
                             error_message is empty string on success or contains error description on failure

        Note:
            After calling this method, the flight controller should be rebooted to
            apply the parameter reset. The reset operation will take effect only
            after the reboot.

        """
        if self.master is None:
            error_msg = _("No flight controller connection available for parameter reset")
            logging_error(error_msg)
            return False, error_msg

        # MAV_CMD_PREFLIGHT_STORAGE command
        # https://mavlink.io/en/messages/common.html#MAV_CMD_PREFLIGHT_STORAGE
        # param1 = 2: Erase all parameters
        success, error_msg = self.send_command_and_wait_ack(
            mavlink.MAV_CMD_PREFLIGHT_STORAGE,
            param1=2,  # Storage action (2 = erase all parameters)
            param2=0,  # Parameter reset (0 = No parameter reset)
            param3=0,  # Mission reset (not used)
            param4=0,  # unused
            param5=0,  # unused
            param6=0,  # unused
            param7=0,  # unused
            timeout=10.0,  # Give more time for parameter reset
            target=target,
        )

        if success:
            logging_info(_("Parameter reset to defaults command confirmed by flight controller"))
            # Clear local cache in params manager
            self._params_manager.fc_parameters.clear()
        else:
            error_msg = _("Parameter reset command failed: %(error)s") % {"error": error_msg}
            logging_error(error_msg)

        return success, error_msg

    def test_motor(
        self, test_sequence_nr: int, motor_letters: str, motor_output_nr: int, throttle_percent: int, timeout_seconds: int
    ) -> tuple[bool, str]:
        """
        Test a specific motor.

        Args:
            test_sequence_nr: Motor test number, this is not the same as the output number!
            motor_letters: Motor letters (for logging purposes only)
            motor_output_nr: Motor output number (for logging purposes only)
            throttle_percent: Throttle percentage (0-100)
            timeout_seconds: Test duration in seconds

        Returns:
            tuple[bool, str]: (success, error_message) - success is True if command was acknowledged successfully,
                             error_message is empty string on success or contains error description on failure

        """
        if self.master is None:
            error_msg = _("No flight controller connection available for motor test")
            logging_error(error_msg)
            return False, error_msg

        # MAV_CMD_DO_MOTOR_TEST command
        # https://mavlink.io/en/messages/common.html#MAV_CMD_DO_MOTOR_TEST
        success, error_msg = self.send_command_and_wait_ack(
            mavlink.MAV_CMD_DO_MOTOR_TEST,
            param1=test_sequence_nr + 1,  # motor test number, this is not the same as the output number!
            param2=mavlink.MOTOR_TEST_THROTTLE_PERCENT,  # throttle type
            param3=throttle_percent,  # throttle value
            param4=timeout_seconds,  # timeout
            param5=0,  # motor count (0=test just the motor specified in param1)
            param6=0,  # test order (0=default/board order)
            param7=0,  # unused
        )

        if success:
            logging_info(
                _(
                    "Motor test command acknowledged: Motor %(seq)s on output %(output)d at %(throttle)d%% thrust"
                    " for %(duration)d seconds"
                ),
                {
                    "seq": motor_letters,
                    "output": motor_output_nr,
                    "throttle": throttle_percent,
                    "duration": timeout_seconds,
                },
            )
        else:
            error_msg = _("Motor test command failed: %(error)s") % {"error": error_msg}
            logging_error(error_msg)

        return success, error_msg

    def test_all_motors(self, nr_of_motors: int, throttle_percent: int, timeout_seconds: int) -> tuple[bool, str]:
        """
        Test all motors simultaneously.

        Args:
            nr_of_motors: Number of motors to test
            throttle_percent: Throttle percentage (0-100)
            timeout_seconds: Test duration in seconds

        Returns:
            tuple[bool, str]: (success, error_message) - success is True if command was acknowledged successfully,
                             error_message is empty string on success or contains error description on failure

        """
        master = self.master
        if master is None:
            error_msg = _("No flight controller connection available for motor test")
            logging_error(error_msg)
            return False, error_msg

        target = self._autopilot_target(master)
        if not isinstance(target[0], int) or target[0] <= 0:
            return False, _("Unable to identify flight controller for command")
        for i in range(nr_of_motors):
            # MAV_CMD_DO_MOTOR_TEST command for all motors
            master.mav.command_long_send(  # pyright: ignore[reportAttributeAccessIssue]
                *target,
                mavlink.MAV_CMD_DO_MOTOR_TEST,
                0,  # confirmation
                param1=i + 1,  # motor number (1-based)
                param2=mavlink.MOTOR_TEST_THROTTLE_PERCENT,  # throttle type
                param3=throttle_percent,  # throttle value
                param4=timeout_seconds,  # timeout
                param5=0,  # motor count (0=all motors when param1=0)
                param6=0,  # test order (0=default/board order)
                param7=0,  # unused
            )
            time_sleep(self.MOTOR_TEST_COMMAND_DELAY)  # to let the FC parse each command individually

        return True, ""

    def test_motors_in_sequence(
        self, start_motor: int, motor_count: int, throttle_percent: int, timeout_seconds: int
    ) -> tuple[bool, str]:
        """
        Test motors in sequence (A, B, C, D, etc.).

        Args:
            start_motor: The first motor to test (1-based index)
            motor_count: Number of motors to test in sequence
            throttle_percent: Throttle percentage (1-100)
            timeout_seconds: Test duration per motor in seconds

        Returns:
            tuple[bool, str]: (success, error_message) - success is True if command was acknowledged successfully,
                             error_message is empty string on success or contains error description on failure

        """
        if self.master is None:
            error_msg = _("No flight controller connection available for motor test")
            logging_error(error_msg)
            return False, error_msg

        # MAV_CMD_DO_MOTOR_TEST command for sequence test
        success, error_msg = self.send_command_and_wait_ack(
            mavlink.MAV_CMD_DO_MOTOR_TEST,
            param1=start_motor,  # starting motor number (1-based)
            param2=mavlink.MOTOR_TEST_THROTTLE_PERCENT,  # throttle type
            param3=throttle_percent,  # throttle value
            param4=timeout_seconds,  # timeout per motor
            param5=motor_count,  # number of motors to test in sequence
            param6=mavlink.MOTOR_TEST_ORDER_SEQUENCE,  # test order (sequence)
            param7=0,  # unused
        )

        if success:
            logging_info(
                _("Sequential motor test command confirmed at %(throttle)d%% for %(duration)d seconds per motor"),
                {
                    "throttle": throttle_percent,
                    "duration": timeout_seconds,
                },
            )
        else:
            error_msg = _("Sequential motor test command failed: %(error)s") % {"error": error_msg}
            logging_error(error_msg)

        return success, error_msg

    def stop_all_motors(self) -> tuple[bool, str]:
        """
        Emergency stop for all motors.

        Returns:
            tuple[bool, str]: (success, error_message) - success is True if command was acknowledged successfully,
                             error_message is empty string on success or contains error description on failure

        """
        if self.master is None:
            error_msg = _("No flight controller connection available for motor stop")
            logging_error(error_msg)
            return False, error_msg

        # Send motor test command with 0% throttle to stop all motors
        success, error_msg = self.send_command_and_wait_ack(
            mavlink.MAV_CMD_DO_MOTOR_TEST,
            param1=0,  # motor number (0 = all motors)
            param2=mavlink.MOTOR_TEST_THROTTLE_PERCENT,  # throttle type
            param3=0,  # throttle value (0% = stop)
            param4=0,  # timeout (0 = immediate stop)
            param5=0,  # motor count (0 = all motors when param1=0)
            param6=0,  # test order (0 = default/board order)
            param7=0,  # unused
        )

        if success:
            logging_info(_("Motor stop command confirmed"))
        else:
            error_msg = _("Motor stop command failed: %(error)s") % {"error": error_msg}
            logging_error(error_msg)

        return success, error_msg

    # Flight mode and servo output telemetry - used by the control surface setup plugin

    def set_flight_mode(self, custom_mode: int) -> tuple[bool, str]:
        """
        Request a vehicle-specific flight mode with MAV_CMD_DO_SET_MODE.

        Args:
            custom_mode: Vehicle-specific mode number, e.g. ArduPlane MANUAL=0, FBWA=5, QSTABILIZE=17

        Returns:
            tuple[bool, str]: (success, error_message)

        """
        if self.master is None:
            error_msg = _("No flight controller connection available for flight mode change")
            logging_error(error_msg)
            return False, error_msg

        success, error_msg = self.send_command_and_wait_ack(
            mavlink.MAV_CMD_DO_SET_MODE,
            param1=float(mavlink.MAV_MODE_FLAG_CUSTOM_MODE_ENABLED),
            param2=float(custom_mode),
            timeout=self.COMMAND_ACK_TIMEOUT,
        )
        if success:
            logging_info(_("Flight mode %(mode)d confirmed"), {"mode": custom_mode})
        else:
            error_msg = _("Flight mode change failed: %(error)s") % {"error": error_msg}
            logging_error(error_msg)
        return success, error_msg

    def request_servo_output_messages(self, interval_microseconds: int = 200_000) -> tuple[bool, str]:
        """Request the SERVO_OUTPUT_RAW stream; zero restores the firmware default interval."""
        return self.send_command_and_wait_ack(
            mavlink.MAV_CMD_SET_MESSAGE_INTERVAL,
            param1=float(mavlink.MAVLINK_MSG_ID_SERVO_OUTPUT_RAW),
            param2=float(interval_microseconds),
            timeout=self.COMMAND_ACK_TIMEOUT_BATTERY,
        )

    # Accelerometer Calibration - uses MAV_CMD_PREFLIGHT_CALIBRATION (param5 controls mode)
    # param5=4  simple one-shot level calibration (AP_InertialSensor::simple_accel_cal)
    # param5=2  level trim / AHRS_TRIM_* adjustment
    # param5=1  interactive 6-position calibration (requires position-confirmation exchange)

    def start_accel_calibration_simple(self) -> tuple[bool, str]:
        """
        Run a simple one-shot accelerometer calibration (vehicle must be level and stationary).

        Sends MAV_CMD_PREFLIGHT_CALIBRATION with param5=4. The FC samples the
        accelerometers until converged, then returns MAV_RESULT_ACCEPTED.

        Returns:
            tuple[bool, str]: (success, error_message)

        """
        if self.master is None:
            error_msg = _("No flight controller connection available for accelerometer calibration")
            logging_error(error_msg)
            return False, error_msg

        success, error_msg, _result = self._send_command_and_wait_ack_with_result(
            mavlink.MAV_CMD_PREFLIGHT_CALIBRATION,
            param5=4.0,  # simple one-shot level calibration
            timeout=self.SIMPLE_ACCEL_CALIBRATION_ACK_TIMEOUT,
            capture_status_text=True,
        )
        if success:
            logging_info(_("Simple accelerometer calibration completed successfully"))
        else:
            logging_error(_("Simple accelerometer calibration failed: %(error)s"), {"error": error_msg})
        return success, error_msg

    def start_accel_calibration_level(self) -> tuple[bool, str]:
        """
        Level-trim the accelerometers to the vehicle's current attitude (sets AHRS_TRIM_*).

        Sends MAV_CMD_PREFLIGHT_CALIBRATION with param5=2. The vehicle must be
        placed level. No multi-step interaction is required.

        Returns:
            tuple[bool, str]: (success, error_message)

        """
        if self.master is None:
            error_msg = _("No flight controller connection available for level calibration")
            logging_error(error_msg)
            return False, error_msg
        if self._abandoned_level_deadline is not None:
            self._drain_abandoned_level_messages()
            if self._abandoned_level_deadline is not None:
                return False, _("The previous level calibration is still finishing; try again shortly")
        if self._level_calibration.active:
            deadline = self._level_calibration.ack_deadline
            if deadline is not None and time_time() < deadline:
                return False, _("A level calibration is already in progress")
            self._reset_level_calibration_state()

        self._level_calibration.retry_count = 0
        self._level_calibration.retry_at = None
        self._level_calibration.failure = None
        self._level_calibration.status_texts.clear()
        return self._send_level_calibration_attempt()

    def abort_level_calibration(self) -> None:
        """Release an abandoned level calibration exchange when its view closes."""
        if (
            self._level_calibration.active
            and self._level_calibration.failure is None
            and self._level_calibration.retry_at is None
        ):
            self._abandoned_level_deadline = self._level_calibration.ack_deadline
        self._reset_level_calibration_state()
        self._drain_abandoned_level_messages()

    def _drain_abandoned_level_messages(self) -> None:
        """Discard queued old replies and wait for the old operation before starting another."""
        master = self.master
        if master is None:
            self._abandoned_level_deadline = None
            return
        try:
            while True:
                msg = master.recv_match(  # pyright: ignore[reportAttributeAccessIssue]
                    type=["COMMAND_ACK", "STATUSTEXT"], blocking=False
                )
                if msg is None:
                    break
                if not self._matches_autopilot(msg, self._selected_command_target()):
                    continue
                if (
                    getattr(msg, "command", None) == mavlink.MAV_CMD_PREFLIGHT_CALIBRATION
                    and self._ack_targets_gcs(msg, master)
                    and msg.result != mavlink.MAV_RESULT_IN_PROGRESS
                ):
                    self._abandoned_level_deadline = None
        except Exception as error:  # pylint: disable=broad-exception-caught
            logging_debug("Could not drain abandoned level calibration messages: %s", error)
            self._abandoned_level_deadline = None
        if self._abandoned_level_deadline is not None and time_time() >= self._abandoned_level_deadline:
            self._abandoned_level_deadline = None

    def _send_level_calibration_attempt(self) -> tuple[bool, str]:
        """Send one level-trim attempt without waiting on the Tk event thread."""
        if self.master is None:
            return False, _("No flight controller connection available for level calibration")
        try:
            # pylint: disable=duplicate-code
            self.master.mav.command_long_send(  # pyright: ignore[reportAttributeAccessIssue]
                *self._autopilot_target(self.master),
                mavlink.MAV_CMD_PREFLIGHT_CALIBRATION,
                0,
                0,
                0,
                0,
                0,
                2.0,
                0,
                0,
            )
            # pylint: enable=duplicate-code
            self._level_calibration.active = True
            self._level_calibration.ack_deadline = time_time() + self.LEVEL_CALIBRATION_ACK_TIMEOUT
            return True, ""
        except Exception as e:  # pylint: disable=broad-exception-caught
            self._reset_level_calibration_state()
            error_msg = _("Failed to send level calibration command: %(error)s") % {"error": str(e)}
            logging_error(error_msg)
            return False, error_msg

    def poll_accel_calibration_level(self) -> tuple[bool, str] | None:
        """Poll a level-trim attempt once; return None while the FC is still working."""
        if not self._level_calibration.active:
            return None
        if self.master is None:
            return self._finish_level_calibration(success=False, error_msg=_("No flight controller connection available"))
        retry_handled, retry_result = self._send_due_level_calibration_retry(time_time())
        if retry_handled:
            return retry_result
        try:
            result = self._receive_level_calibration_ack()
        except Exception as e:  # pylint: disable=broad-exception-caught
            error_msg = _("Failed to receive level calibration acknowledgment: %(error)s") % {"error": str(e)}
            return self._finish_level_calibration(success=False, error_msg=error_msg)
        if result is not None:
            return result
        return self._resolve_level_calibration_progress(time_time())

    def _send_due_level_calibration_retry(self, now: float) -> tuple[bool, tuple[bool, str] | None]:
        """Send a cooldown retry when due and report whether retry state handled this poll."""
        retry_at = self._level_calibration.retry_at
        if retry_at is None:
            return False, None
        if now < retry_at:
            return True, None
        self._level_calibration.retry_at = None
        self._level_calibration.failure = None
        self._level_calibration.status_texts.clear()
        success, error_msg = self._send_level_calibration_attempt()
        if not success:
            return True, self._finish_level_calibration(success=False, error_msg=error_msg)
        return True, None

    def _receive_level_calibration_ack(self) -> tuple[bool, str] | None:
        """Drain queued level-calibration ACK/STATUSTEXT messages once."""
        master = self.master
        if master is None:
            return self._finish_level_calibration(success=False, error_msg=_("No flight controller connection available"))
        while True:
            msg = master.recv_match(  # pyright: ignore[reportAttributeAccessIssue]
                type=["COMMAND_ACK", "STATUSTEXT"], blocking=False
            )
            if msg is None:
                return None
            if not self._matches_autopilot(msg, self._selected_command_target()):
                continue
            message_type = getattr(msg, "get_type", None)
            if callable(message_type) and message_type() == "STATUSTEXT":
                raw_text = msg.text
                status_text = (
                    (raw_text.decode("utf-8", errors="replace") if isinstance(raw_text, bytes) else str(raw_text))
                    .rstrip("\x00")
                    .strip()
                )
                if status_text:
                    self._level_calibration.status_texts.append(status_text)
                continue
            if getattr(msg, "command", None) != mavlink.MAV_CMD_PREFLIGHT_CALIBRATION or not self._ack_targets_gcs(
                msg, master
            ):
                continue
            result = int(msg.result)
            if result == mavlink.MAV_RESULT_ACCEPTED:
                logging_info(_("Level calibration completed successfully"))
                return self._finish_level_calibration(success=True, error_msg="")
            if result == mavlink.MAV_RESULT_IN_PROGRESS or self._level_calibration.failure is not None:
                continue
            error_msg = self._level_calibration_result_message(result)
            self._level_calibration.failure = _CommandAckFailure(
                result=result,
                error_message=error_msg,
                grace_deadline=time_time() + self.COMMAND_ACK_STATUS_TEXT_GRACE,
            )

    @staticmethod
    def _level_calibration_result_message(result: int) -> str:
        """Translate a terminal MAV_RESULT returned for level calibration."""
        result_messages = {
            mavlink.MAV_RESULT_TEMPORARILY_REJECTED: _("Command temporarily rejected"),
            mavlink.MAV_RESULT_DENIED: _("Command denied"),
            mavlink.MAV_RESULT_UNSUPPORTED: _("Command unsupported"),
            mavlink.MAV_RESULT_FAILED: _("Command failed"),
        }
        return result_messages.get(
            result,
            _("Command acknowledgment with unknown result: %(result)d") % {"result": result},
        )

    def _resolve_level_calibration_progress(self, now: float) -> tuple[bool, str] | None:
        """Resolve a failed ACK after its text grace window, or return a timeout."""
        failure = self._level_calibration.failure
        if failure is not None:
            if now < failure.grace_deadline:
                return None
            if (
                failure.result == mavlink.MAV_RESULT_TEMPORARILY_REJECTED
                and self._level_calibration.retry_count < self.LEVEL_CALIBRATION_MAX_RETRIES
            ):
                self._level_calibration.retry_count += 1
                self._level_calibration.retry_at = now + self.LEVEL_CALIBRATION_RETRY_DELAY
                logging_info(_("Level calibration was temporarily rejected; retrying after the calibration cooldown."))
                return None
            error_msg = self._level_calibration_error_with_status(failure.error_message)
            return self._finish_level_calibration(success=False, error_msg=error_msg)

        deadline = self._level_calibration.ack_deadline
        if deadline is not None and now >= deadline:
            self._abandoned_level_deadline = now + self.LEVEL_CALIBRATION_LATE_ACK_GUARD
            error_msg = _("Command acknowledgment timeout after %(timeout).1f seconds") % {
                "timeout": self.LEVEL_CALIBRATION_ACK_TIMEOUT
            }
            error_msg = self._level_calibration_error_with_status(error_msg)
            return self._finish_level_calibration(success=False, error_msg=error_msg)
        return None

    def _level_calibration_error_with_status(self, error_msg: str) -> str:
        """Append any STATUSTEXT messages received for the current level attempt."""
        return (
            f"{error_msg}: {'; '.join(self._level_calibration.status_texts)}"
            if self._level_calibration.status_texts
            else error_msg
        )

    def _reset_level_calibration_state(self) -> None:
        """Clear all in-memory state for the current level-trim operation."""
        self._level_calibration.active = False
        self._level_calibration.ack_deadline = None
        self._level_calibration.retry_at = None
        self._level_calibration.failure = None
        self._level_calibration.status_texts.clear()

    def _finish_level_calibration(self, *, success: bool, error_msg: str) -> tuple[bool, str]:
        """Finish and reset the current level-trim operation."""
        if not success:
            logging_error(_("Level calibration failed: %(error)s"), {"error": error_msg})
        self._reset_level_calibration_state()
        return success, error_msg

    def send_accel_calibration_full_start(self) -> tuple[bool, str]:
        """
        Start the interactive 6-position accelerometer calibration (param5=1).

        This method only sends the start command and returns immediately; it does
        NOT wait for the final COMMAND_ACK.  The full protocol requires the GCS to
        confirm each position via confirm_accel_vehicle_pos() in response to
        COMMAND_LONG messages polled with poll_accel_cal_vehicle_pos().

        Returns:
            tuple[bool, str]: (success, error_message) - True if the command was
                              sent without a communication error, not calibration success.

        """
        if self.master is None:
            error_msg = _("No flight controller connection available for full accelerometer calibration")
            logging_error(error_msg)
            return False, error_msg

        try:
            self.master.mav.command_long_send(  # pyright: ignore[reportAttributeAccessIssue]
                *self._autopilot_target(self.master),
                mavlink.MAV_CMD_PREFLIGHT_CALIBRATION,
                # pylint: disable=duplicate-code
                0,  # confirmation
                0,  # param1: gyro (0 = no gyro cal)
                0,  # param2: mag
                0,  # param3: pressure
                0,  # param4: radio
                1,  # param5: full 6-position interactive accel cal
                0,  # param6: reserved
                0,  # param7: reserved
                # pylint: enable=duplicate-code
            )
            logging_info(_("Full accelerometer calibration start command sent"))
            self._last_accel_cal_vehicle_pos = None
            return True, ""
        except Exception as e:  # pylint: disable=broad-exception-caught
            error_msg = _("Failed to send full accelerometer calibration command: %(error)s") % {"error": str(e)}
            logging_error(error_msg)
            return False, error_msg

    def poll_accel_cal_vehicle_pos(self) -> int | None:
        """
        Poll for a position-request COMMAND_LONG from the FC during full accel calibration.

        ArduPilot sends COMMAND_LONG with command=MAV_CMD_ACCELCAL_VEHICLE_POS (42429)
        every second while waiting for position confirmation.  Special values
        ACCELCAL_VEHICLE_POS_SUCCESS and ACCELCAL_VEHICLE_POS_FAILED signal completion.

        Drains all duplicate messages and returns only the latest position, ensuring
        the GUI wizard doesn't get stuck on stale messages after confirming a position.

        Returns:
            int: The ACCELCAL_VEHICLE_POS enum value if a message arrived, else None.

        """
        if self.master is None:
            return None

        try:
            # Drain all pending ACCELCAL_VEHICLE_POS messages and keep only the latest
            latest_pos: int | None = None
            while True:
                msg = self.master.recv_match(  # pyright: ignore[reportAttributeAccessIssue]
                    type="COMMAND_LONG", blocking=False
                )
                if msg is None:
                    break
                if not self._matches_autopilot(msg, self._selected_command_target()):
                    continue
                if msg.command == mavlink.MAV_CMD_ACCELCAL_VEHICLE_POS:
                    latest_pos = int(msg.param1)

            if latest_pos is None:
                return None

            # Suppress duplicate: return None if the position hasn't changed since last poll.
            # This prevents the UI from re-enabling Continue on a stale position value
            # that was already confirmed by the user.
            if latest_pos == self._last_accel_cal_vehicle_pos:
                return None

            self._last_accel_cal_vehicle_pos = latest_pos
            return latest_pos
        except Exception as e:  # pylint: disable=broad-exception-caught
            logging_debug(_("Exception while polling ACCELCAL_VEHICLE_POS: %(error)s"), {"error": str(e)})
        return None

    def confirm_accel_vehicle_pos(self, position: int) -> tuple[bool, str]:
        """
        Confirm that the vehicle is in the requested calibration position.

        Sends COMMAND_LONG with MAV_CMD_ACCELCAL_VEHICLE_POS back to the FC.
        Call this after the user has placed the vehicle in the position returned
        by poll_accel_cal_vehicle_pos().

        Args:
            position: The ACCELCAL_VEHICLE_POS enum value (1-6) to confirm.

        Returns:
            tuple[bool, str]: (success, error_message)

        """
        if self.master is None:
            error_msg = _("No flight controller connection available to confirm calibration position")
            logging_error(error_msg)
            return False, error_msg

        try:
            self.master.mav.command_long_send(  # pyright: ignore[reportAttributeAccessIssue]
                *self._autopilot_target(self.master),
                mavlink.MAV_CMD_ACCELCAL_VEHICLE_POS,
                0,  # confirmation
                float(position),  # param1: position enum value
                # pylint: disable=duplicate-code
                0,
                0,
                0,
                0,
                0,
                0,
                # pylint: enable=duplicate-code
            )
            logging_debug(_("Sent ACCELCAL_VEHICLE_POS confirmation for position %d"), position)
            return True, ""
        except Exception as e:  # pylint: disable=broad-exception-caught
            error_msg = _("Failed to send position confirmation: %(error)s") % {"error": str(e)}
            logging_error(error_msg)
            return False, error_msg

    def poll_scaled_imu(self) -> tuple[float, float, float] | None:
        """
        Read the latest SCALED_IMU message from the flight controller.

        Returns:
            tuple[float, float, float] | None: (xacc, yacc, zacc) in milli-g, or None if no message arrived.

        """
        if self.master is None:
            return None
        try:
            # Drain the receive buffer and keep only the most recent message.
            latest = None
            while True:
                msg = self.master.recv_match(  # pyright: ignore[reportAttributeAccessIssue]
                    type="SCALED_IMU", blocking=False
                )
                if msg is None:
                    break
                if not self._matches_autopilot(msg, self._selected_command_target()):
                    continue
                latest = msg
            if latest is None:
                return None
            return float(latest.xacc), float(latest.yacc), float(latest.zacc)
        except Exception as e:  # pylint: disable=broad-exception-caught
            logging_debug(_("Exception while polling SCALED_IMU: %(error)s"), {"error": str(e)})
            return None

    def request_scaled_imu_messages(self, interval_microseconds: int = 200_000) -> tuple[bool, str]:
        """
        Request periodic SCALED_IMU messages from the flight controller.

        Uses MAV_CMD_SET_MESSAGE_INTERVAL to ask the FC to stream SCALED_IMU
        at the given interval.  A single attempt is made (no retries) with a
        short ACK timeout so the caller is not blocked for long.

        Args:
            interval_microseconds: Desired interval in µs (default: 200 000 µs = 5 Hz)

        Returns:
            tuple[bool, str]: (success, error_message)

        """
        if self.master is None:
            error_msg = _("No flight controller connection available for SCALED_IMU stream request")
            logging_debug(error_msg)
            return False, error_msg

        success, error_msg = self.send_command_and_wait_ack(
            mavlink.MAV_CMD_SET_MESSAGE_INTERVAL,
            param1=float(mavlink.MAVLINK_MSG_ID_SCALED_IMU),
            param2=float(interval_microseconds),
            timeout=self.COMMAND_ACK_TIMEOUT_BATTERY,
        )
        if success:
            logging_debug(
                _("SCALED_IMU stream requested at %(interval)d µs interval"),
                {"interval": interval_microseconds},
            )
        else:
            logging_debug(_("SCALED_IMU stream request failed: %(error)s"), {"error": error_msg})
        return success, error_msg

    def request_rc_receiver_messages(self, interval_microseconds: int = 200_000) -> tuple[bool, str]:
        """Request channel and receiver status streams; zero restores firmware defaults."""
        return self._request_message_intervals(
            (mavlink.MAVLINK_MSG_ID_RC_CHANNELS, mavlink.MAVLINK_MSG_ID_SYS_STATUS), interval_microseconds
        )

    def get_message_interval(self, message_id: int) -> int | None:
        """Query the current interval, falling back to the legacy command on older firmware."""
        interval = self._query_message_interval(
            message_id, mavlink.MAV_CMD_REQUEST_MESSAGE, float(mavlink.MAVLINK_MSG_ID_MESSAGE_INTERVAL), float(message_id)
        )
        if interval is not None:
            return interval
        return self._query_message_interval(message_id, mavlink.MAV_CMD_GET_MESSAGE_INTERVAL, float(message_id), 0)

    def _query_message_interval(self, message_id: int, command: int, param1: float, param2: float) -> int | None:
        """Read the interval response even if it precedes the ACK."""
        master = self.master
        if master is None:
            return None
        target = self._message_interval_target()
        if target is None:
            return None
        try:
            # Discard stale responses before the request.
            while master.recv_match(type="MESSAGE_INTERVAL", blocking=False) is not None:
                pass
            self._write_command_long(
                master,
                command,
                (param1, param2, 0, 0, 0, 0, 0),
                verify_serial_write=False,
                target=target,
            )
            deadline = time_time() + self.COMMAND_ACK_TIMEOUT_MESSAGE_INTERVAL
            while time_time() < deadline:
                msg = master.recv_match(type=["MESSAGE_INTERVAL", "COMMAND_ACK"], blocking=False)
                if msg is None:
                    time_sleep(0.01)
                    continue
                if message_source(msg) != target:
                    continue
                if getattr(msg, "get_type", lambda: "")() == "MESSAGE_INTERVAL":
                    interval = getattr(msg, "interval_us", 0)
                    if getattr(msg, "message_id", None) == message_id:
                        return interval if isinstance(interval, int) and (interval == -1 or interval > 0) else None
                elif (
                    getattr(msg, "command", None) == command
                    and self._ack_targets_gcs(msg, master)
                    and getattr(msg, "result", None) not in (mavlink.MAV_RESULT_ACCEPTED, mavlink.MAV_RESULT_IN_PROGRESS)
                ):
                    return None
        except Exception as error:  # pylint: disable=broad-exception-caught
            logging_debug("Could not query message interval: %s", error)
        return None

    def _message_interval_target(self) -> tuple[int, int] | None:
        """Resolve the selected autopilot's source for interval replies."""
        return selected_autopilot_source(getattr(self._connection_manager, "info", None), self.master)

    def _autopilot_target(self, master: MavlinkConnection) -> tuple[int, int]:
        return autopilot_request_target(getattr(self._connection_manager, "info", None), master)

    def set_message_interval(self, message_id: int, interval_microseconds: int) -> tuple[bool, str, bool]:
        """Set one message interval and return success, error text, and whether the controller rejected it."""
        target = self._message_interval_target()
        if target is None:
            return False, _("Unable to identify flight controller for message interval command"), False
        success, error, result = self._send_command_and_wait_ack_with_result(
            mavlink.MAV_CMD_SET_MESSAGE_INTERVAL,
            param1=float(message_id),
            param2=float(interval_microseconds),
            timeout=self.COMMAND_ACK_TIMEOUT_MESSAGE_INTERVAL,
            ack_source=target,
        )
        rejected = result in (
            mavlink.MAV_RESULT_TEMPORARILY_REJECTED,
            mavlink.MAV_RESULT_DENIED,
            mavlink.MAV_RESULT_UNSUPPORTED,
            mavlink.MAV_RESULT_FAILED,
        )
        return success, error, rejected

    def _request_message_intervals(self, message_ids: tuple[int, ...], interval_microseconds: int) -> tuple[bool, str]:
        """Request each stream, collecting errors while attempting all messages."""
        errors = []
        for message_id in message_ids:
            success, error = self.send_command_and_wait_ack(
                mavlink.MAV_CMD_SET_MESSAGE_INTERVAL,
                param1=float(message_id),
                param2=float(interval_microseconds),
                timeout=self.COMMAND_ACK_TIMEOUT_BATTERY,
            )
            if not success:
                errors.append(error)
        return not errors, "; ".join(errors)

    def request_periodic_battery_status(self, interval_microseconds: int = 1000000) -> tuple[bool, str]:
        """
        Request periodic BATTERY_STATUS messages from the flight controller.

        Args:
            interval_microseconds: Message interval in microseconds (default: 1 second = 1,000,000 microseconds)

        Returns:
            tuple[bool, str]: (success, error_message) - success is True if command was acknowledged successfully,
                             error_message is empty string on success or contains error description on failure

        """
        master = self.master
        if master is None:
            error_msg = _("No flight controller connection available for battery status request")
            logging_debug(error_msg)
            return False, error_msg

        target = self._autopilot_target(master)
        last_error = ""
        request_succeeded = False
        for attempt in range(self.BATTERY_STATUS_REQUEST_ATTEMPTS):
            success, error_msg = self.send_command_and_wait_ack(
                mavlink.MAV_CMD_SET_MESSAGE_INTERVAL,
                param1=mavlink.MAVLINK_MSG_ID_BATTERY_STATUS,  # message ID (BATTERY_STATUS)
                param2=interval_microseconds,  # interval in microseconds
                param3=0,
                param4=0,
                param5=0,
                param6=0,
                param7=0,
                timeout=self.COMMAND_ACK_TIMEOUT_BATTERY,
                target=target,
            )
            if success:
                request_succeeded = True
                logging_debug(
                    _("BATTERY_STATUS stream request attempt %(attempt)d confirmed"),
                    {"attempt": attempt + 1},
                )
            else:
                last_error = error_msg
                logging_debug(
                    _("BATTERY_STATUS stream request attempt %(attempt)d failed: %(error)s"),
                    {"attempt": attempt + 1, "error": error_msg},
                )
            time_sleep(self.BATTERY_STATUS_REQUEST_DELAY)

        if not request_succeeded:
            error_msg = _("Failed to request periodic battery status: %(error)s") % {"error": last_error}
            logging_debug(error_msg)
            return False, error_msg

        logging_debug(
            _("Periodic BATTERY_STATUS messages confirmed every %(interval)d microseconds"),
            {"interval": interval_microseconds},
        )
        time_sleep(self.BATTERY_STATUS_ACTIVATION_WAIT)
        return True, ""

    def _store_battery_status(self, battery_status: Any, received_at: float) -> None:  # noqa: ANN401
        """Cache one battery measurement with its original receipt time."""
        battery_id = int(battery_status.id)
        voltages = cast("Sequence[int]", battery_status.voltages)
        # Extension fields are absent from MAVLink 1 messages.
        voltages_ext = cast("Sequence[int]", getattr(battery_status, "voltages_ext", ()))
        voltage, current = convert_battery_telemetry_units(
            battery_status_millivolts(voltages, voltages_ext), battery_status.current_battery
        )
        self._last_battery_statuses[battery_id] = (voltage, current, received_at)

    def _read_cached_battery_statuses(self, target: tuple[int, int] | None) -> None:
        """Recover packets parsed by other readers without extending their freshness."""
        messages = getattr(self.master, "messages", {})
        if not isinstance(messages, dict):
            return
        for battery_id in get_enabled_battery_ids(self._params_manager.fc_parameters):
            battery_status = messages.get(f"BATTERY_STATUS[{battery_id}]", messages.get("BATTERY_STATUS"))
            if (
                battery_status is None
                or battery_status.id != battery_id
                or not self._matches_autopilot(battery_status, target)
            ):
                continue
            received_at = getattr(battery_status, "_timestamp", 0)
            if isinstance(received_at, (int, float)) and received_at > 0:
                self._store_battery_status(battery_status, received_at)

    def get_battery_statuses(self) -> tuple[dict[int, tuple[float, float]] | None, str]:
        """Get recent battery voltage and current readings, keyed by MAVLink battery ID."""
        master = self.master
        target = self._autopilot_target(master) if master is not None else None
        if target is not None and (not isinstance(target[0], int) or target[0] <= 0):
            target = None
        if (master, target) != self._battery_status_session:
            self._last_battery_statuses.clear()
            self._battery_status_session = (master, target)
        if not self._params_manager.fc_parameters or master is None:
            return None, _("No flight controller connection or parameters available")
        if not self.is_battery_monitoring_enabled():
            self._last_battery_statuses.clear()
            return None, _("Battery monitoring is not enabled")

        try:
            while battery_status := master.recv_match(  # pyright: ignore[reportAttributeAccessIssue]
                type="BATTERY_STATUS", blocking=False, timeout=self.BATTERY_STATUS_TIMEOUT
            ):
                if self._matches_autopilot(battery_status, target):
                    self._store_battery_status(battery_status, time_time())
            self._read_cached_battery_statuses(target)
        except Exception as e:  # pylint: disable=broad-exception-caught
            logging_debug(_("Failed to get battery statuses from telemetry: %(error)s"), {"error": str(e)})

        now = time_time()
        enabled_battery_ids = get_enabled_battery_ids(self._params_manager.fc_parameters)
        self._last_battery_statuses = {
            battery_id: status
            for battery_id, status in self._last_battery_statuses.items()
            if battery_id in enabled_battery_ids and now - status[2] < self.BATTERY_STATUS_CACHE_TIME
        }
        if self._last_battery_statuses:
            return {
                battery_id: (voltage, current) for battery_id, (voltage, current, _time) in self._last_battery_statuses.items()
            }, ""
        return None, _("Battery status not available from telemetry")

    def get_voltage_thresholds(self) -> tuple[float, float]:
        """
        Get battery voltage thresholds for motor testing safety.

        Returns:
            tuple[float, float]: (min_voltage, max_voltage) for safe motor testing

        """
        vehicle_type = getattr(self._connection_manager.info, "vehicle_type", "")
        return calculate_voltage_thresholds(
            self._params_manager.fc_parameters, vehicle_type if isinstance(vehicle_type, str) else ""
        )

    def is_battery_monitoring_enabled(self) -> bool:
        """
        Check if battery monitoring is enabled.

        Returns:
            bool: True if any battery monitor is enabled, False otherwise

        """
        return is_battery_monitoring_enabled(self._params_manager.fc_parameters)

    def get_frame_info(self) -> tuple[int, int]:
        """
        Get frame class and frame type from flight controller parameters.

        Returns:
            tuple[int, int]: (frame_class, frame_type)

        """
        vehicle_type = getattr(self._connection_manager.info, "vehicle_type", "")
        return get_frame_info(self._params_manager.fc_parameters, vehicle_type if isinstance(vehicle_type, str) else "")

    def start_compass_calibration(self) -> tuple[bool, str]:
        """
        Start compass calibration for all compasses.

        Returns:
            tuple[bool, str]: (success, error_message)

        """
        if self.master is None:
            error_msg = _("No flight controller connection available for compass calibration")
            logging_error(error_msg)
            return False, error_msg

        target = self._autopilot_target(self.master)
        logging_debug(
            _(
                "Sending compass calibration start command to target %(system)s/%(component)s with params p1=%(p1)s p2=%(p2)s "
                "p3=%(p3)s"
            ),
            {
                "system": target[0],
                "component": target[1],
                "p1": 0,
                "p2": 1,
                "p3": 1,
            },
        )
        success, error_msg, _result_code = self._send_command_and_wait_ack_with_result(
            mavlink.MAV_CMD_DO_START_MAG_CAL,
            param1=0,  # All compasses
            param2=1,  # Retry
            param3=1,  # Autosave
            param4=0,  # unused
            param5=0,  # unused
            param6=0,  # unused
            param7=0,  # unused
            timeout=5.0,
            capture_status_text=True,
            start_confirmation=("MAG_CAL_PROGRESS", self._compass_calibration_started),
        )
        if success:
            logging_info(_("Compass calibration start command confirmed"))
        else:
            error_msg = _("Compass calibration start failed: %(error)s") % {"error": error_msg}
            logging_error(error_msg)
        return success, error_msg

    def cancel_compass_calibration(self) -> tuple[bool, str]:
        """
        Cancel an ongoing compass calibration.

        Returns:
            tuple[bool, str]: (success, error_message)

        """
        if self.master is None:
            error_msg = _("No flight controller connection available to cancel compass calibration")
            logging_error(error_msg)
            return False, error_msg

        success, error_msg = self.send_command_and_wait_ack(
            mavlink.MAV_CMD_DO_CANCEL_MAG_CAL,
            param1=0,  # Cancel all
            param2=0,  # unused
            param3=0,  # unused
            param4=0,  # unused
            param5=0,  # unused
            param6=0,  # unused
            param7=0,  # unused
            timeout=5.0,
        )
        if success:
            logging_info(_("Compass calibration cancel command confirmed"))
        else:
            error_msg = _("Compass calibration cancel failed: %(error)s") % {"error": error_msg}
            logging_error(error_msg)
        return success, error_msg

    def get_compass_calibration_progress(self) -> list[CompassCalibrationUpdate]:
        """
        Listen for MAG_CAL_PROGRESS or MAG_CAL_REPORT messages from the FC.

        Empties the MAVLink buffer and returns a list of updates for all compasses.
        We intentionally use recv_msg() instead of recv_match(type=[...]) here.
        recv_match() still filters by message type and can discard MAG_CAL_PROGRESS
        while waiting for a report message, which makes the GUI appear frozen.

        Returns:
            list[dict]: A list of dictionaries containing calibration status updates.

        """
        if self.master is None:
            return []

        results: list[CompassCalibrationUpdate] = []
        try:
            while True:
                msg = self.master.recv_msg()  # pyright: ignore[reportAttributeAccessIssue]
                if msg is None:
                    break

                if not self._matches_autopilot(msg, self._selected_command_target()):
                    continue
                msg_type = msg.get_type()

                if msg_type in ["HEARTBEAT", "TIMESYNC", "PARAM_VALUE"]:
                    continue  # ignore these periodic messages

                if msg_type == "MAG_CAL_REPORT":
                    results.append(
                        {
                            "type": "REPORT",
                            "compass_id": msg.compass_id,
                            "status": msg.cal_status,
                            "fitness": msg.fitness,
                            "saved": msg.autosaved,
                        }
                    )
                    logging_debug(
                        _("Compass calibration report queued for compass %(compass_id)s: status=%(status)s saved=%(saved)s"),
                        {"compass_id": msg.compass_id, "status": msg.cal_status, "saved": msg.autosaved},
                    )
                    continue

                if msg_type == "MAG_CAL_PROGRESS":
                    results.append(
                        {
                            "type": "PROGRESS",
                            "compass_id": msg.compass_id,
                            "status": msg.cal_status,
                            "completion_pct": msg.completion_pct,
                            "direction_x": msg.direction_x,
                            "direction_y": msg.direction_y,
                            "direction_z": msg.direction_z,
                        }
                    )
                    logging_debug(
                        _("Compass calibration progress queued for compass %(compass_id)s: pct=%(pct)s status=%(status)s"),
                        {"compass_id": msg.compass_id, "pct": msg.completion_pct, "status": msg.cal_status},
                    )
                    continue

                if msg_type == "STATUSTEXT":
                    status_text = self._extract_status_text(msg)
                    status_severity = getattr(msg, "severity", None)
                    compass_match = re.search(r"Mag\((\d+)\)", status_text)
                    compass_id = int(compass_match.group(1)) if compass_match else None
                    results.append(
                        {
                            "type": "STATUS_TEXT",
                            "compass_id": compass_id,
                            "status": status_severity if status_severity is not None else 0,
                            "text": status_text,
                        }
                    )
                    logging_debug(
                        _("Compass calibration status text received: severity=%(severity)s text=%(text)s"),
                        {"severity": status_severity, "text": status_text},
                    )
                    continue

                logging_debug(
                    _("Ignoring non calibration MAVLink message during compass calibration poll: %(message_type)s"),
                    {"message_type": msg_type},
                )

        except Exception as e:  # pylint: disable=broad-exception-caught
            logging_debug(_("Error reading compass calibration progress: %(error)s"), {"error": str(e)})

        return results
