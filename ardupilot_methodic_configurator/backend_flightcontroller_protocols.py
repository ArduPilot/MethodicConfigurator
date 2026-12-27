"""
Protocol interfaces for flight controller component managers.

These protocols define the contracts between the main FlightController class
and its component managers, enabling dependency injection and better testability.

Type Checking Pattern:
    To avoid circular imports, implementations should import these protocols
    using TYPE_CHECKING guard:

        from typing import TYPE_CHECKING
        if TYPE_CHECKING:
            from ardupilot_methodic_configurator.backend_flightcontroller_protocols import (
                FlightControllerConnectionProtocol,
            )

    This allows type hints to reference the protocol without runtime import,
    preventing circular dependency issues.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2024-2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

from collections.abc import Callable, Sequence
from enum import Enum, auto
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol, TypeAlias

import serial.tools.list_ports_common

from ardupilot_methodic_configurator.data_model_flightcontroller_info import FlightControllerInfo
from ardupilot_methodic_configurator.data_model_par_dict import ParDict


class FileUploadCheckStatus(Enum):
    """Outcomes from checking whether a local file needs to be uploaded."""

    ALREADY_CURRENT = auto()
    NEEDS_UPLOAD = auto()
    VERIFICATION_FAILED = auto()


class FileUploadResult(Enum):
    """Outcomes from an attempted file upload operation."""

    ALREADY_CURRENT = auto()
    VERIFICATION_FAILED = auto()
    LOCAL_FILE_MISSING = auto()
    EMPTY_LOCAL_FILE = auto()
    UPLOADED = auto()
    UPLOAD_FAILED = auto()


if TYPE_CHECKING:
    from ardupilot_methodic_configurator.backend_flightcontroller_bootloader import SerialDeviceIdentity
    from ardupilot_methodic_configurator.backend_flightcontroller_commands import CompassCalibrationUpdate
    from ardupilot_methodic_configurator.backend_flightcontroller_files import FlightControllerLogFile, LastLogDownloadResult

# Type alias for MAVLink connection to avoid type checker issues
# We define MavlinkConnection as a protocol-like type to represent any MAVLink connection object
if TYPE_CHECKING:
    # During type checking, import the actual mavutil module for better type hints
    from pymavlink import mavutil
    from pymavlink.dialects.v20.ardupilotmega import MAVLink_autopilot_version_message

    # Use a union of known connection types for better type safety
    # Note: mavutil.mavlink_connection() returns different types based on the connection string
    MavlinkConnection: TypeAlias = (
        mavutil.mavserial  # a serial mavlink port
        | mavutil.mavudp  # a UDP mavlink socket
        | mavutil.mavtcp  # a TCP mavlink socket
        | mavutil.mavtcpin  # a TCP input mavlink socket
        | mavutil.mavmcast  # a UDP multicast mavlink socket
        | mavutil.mavwebsocket  # Mavlink WebSocket server, single client only
        | mavutil.mavwebsocket_client  # client using WebSocket over TCP with WS and WSS support
    )
else:
    # At runtime, we don't need the actual types
    from pymavlink import mavutil

    MavlinkConnection: TypeAlias = object


class FlightControllerConnectionProtocol(Protocol):  # pylint: disable=too-many-public-methods
    """
    Protocol for flight controller connection management.

    The connection manager is the single source of truth for:
    - master: MAVLink connection object
    - comport: Current serial/network port
    - info: Flight controller metadata (connection manager is sole mutator)

    Dependencies:
        Required at construction:
            - info: FlightControllerInfo (shared state, can be provided or created)
            - baudrate: int (default baud rate for serial connections)
            - network_ports: list[str] (list of network ports to try)
    """

    @property
    def master(self) -> MavlinkConnection | None:
        """Get the current MAVLink connection object."""

    @property
    def info(self) -> FlightControllerInfo:  # pyright: ignore[reportInvalidTypeForm]
        """Get flight controller information (connection manager is sole mutator)."""
        ...

    @property
    def comport(self) -> mavutil.SerialPort | serial.tools.list_ports_common.ListPortInfo | None:
        """Get the current communication port."""

    @property
    def comport_device(self) -> str: ...

    @property
    def baudrate(self) -> int:
        """Get the default baud rate for serial connections."""
        ...

    @property
    def active_baudrate(self) -> int:
        """Get the baud rate used for the current or most recent serial session."""
        ...

    @property
    def bootloader_only(self) -> bool:
        """Return True when the last connection is a serial port answering only with the bootloader."""
        ...

    @property
    def bootloader_device_identity(self) -> "SerialDeviceIdentity | None":
        """Return the USB identity captured when the bootloader connection was accepted."""
        ...

    def discover_connections(
        self,
        progress_callback: Callable[[int, int], None] | None = None,
        preserved_connections: Sequence[str] | None = None,
    ) -> None: ...

    def disconnect(self) -> None: ...

    def start_gcs_heartbeat(self) -> None: ...

    def add_connection(self, connection_string: str) -> bool: ...

    def connect(  # pylint: disable=too-many-arguments
        self,
        device: str,
        progress_callback: Callable[[int, int], None] | None = None,
        log_errors: bool = True,
        baudrate: int | None = None,
        *,
        timeout: int = 5,
        allow_bootloader: bool = False,
        expected_target: tuple[int, int] | None = None,
        expected_uid: str = "",
    ) -> str: ...

    def create_connection_with_retry(  # pylint: disable=too-many-arguments, too-many-positional-arguments
        self,
        progress_callback: Callable[[int, int], None] | None,
        retries: int,
        timeout: int,
        baudrate: int,
        log_errors: bool,
        reconnect_progress_callback: Callable[[int, int], None] | None = None,
        is_reconnect: bool = False,
        expected_target: tuple[int, int] | None = None,
        expected_uid: str = "",
    ) -> str: ...

    def autopilot_address_in_use(self, target: tuple[int, int]) -> bool: ...

    def confirm_autopilot_address(self, target: tuple[int, int]) -> bool: ...

    def get_serial_ports(self) -> list[serial.tools.list_ports_common.ListPortInfo]:
        """Get all available serial ports."""
        ...

    def get_network_ports(self) -> list[str]:
        """Get all available network ports."""
        ...

    def get_connection_tuples(self) -> list[tuple[str, str]]: ...

    def set_master_for_testing(self, master: MavlinkConnection | None) -> None:
        """
        Set the MAVLink connection for testing purposes.

        WARNING: This is a testing-only method that properly initializes connection state.
        Do not use in production code - use connect() instead.

        Args:
            master: The MAVLink connection object or None

        """

    @property
    def banner_text_buffer(self) -> list[str]: ...

    @property
    def status_text_buffer(self) -> list[str]: ...

    @property
    def status_text_display_buffer(self) -> list[str]: ...

    def poll_status_text(self) -> list[str]: ...

    def _detect_vehicles_from_heartbeats(
        self, timeout: int, return_after_first_heartbeat: bool = False
    ) -> dict[tuple[int, int], Any]: ...

    def _extract_firmware_type_from_banner(self, banner_msgs: list[str], os_custom_version_index: int | None) -> str: ...

    def _extract_chibios_version_from_banner(self, banner_msgs: list[str]) -> tuple[str, int | None]: ...

    def _select_supported_autopilot(self, detected_vehicles: dict[tuple[int, int], Any]) -> str: ...

    def _populate_flight_controller_info(self, m: "MAVLink_autopilot_version_message") -> None: ...

    def _retrieve_autopilot_version_and_banner(self, timeout: int) -> str: ...


class FlightControllerParamsProtocol(Protocol):
    """
    Protocol for flight controller parameter operations.

    Dependencies:
        Required at construction:
            - connection_manager: FlightControllerConnectionProtocol (to access master, info, comport_device)
        Optional at construction:
            - fc_parameters: dict[str, float] (shared parameter dictionary, created if not provided)
    """

    # Class constant exposed as property for backward compatibility
    PARAM_FETCH_POLL_DELAY: float
    download_complete: bool

    @property
    def default_system_id(self) -> int | None:
        """Return the controller's downloaded default system ID when available."""
        ...

    @property
    def fc_parameters(self) -> dict[str, float]:
        """Get the parameter dictionary."""
        ...

    @fc_parameters.setter
    def fc_parameters(self, value: dict[str, float]) -> None:
        """Set the parameter dictionary."""

    def download_params(
        self,
        progress_callback: Callable[[int, int], None] | None,
        parameter_values_filename: Path | None,
        parameter_defaults_filename: Path | None,
        *,
        response_timeout: float | None = None,
        cancellation_requested: Callable[[], bool] | None = None,
    ) -> tuple[dict[str, float], ParDict]: ...

    def set_param(self, param_name: str, param_value: float) -> tuple[bool, str]: ...

    def fetch_param(self, param_name: str, timeout: int) -> float | None: ...

    def get_nonexistent_parameters(
        self, param_names: list[str], timeout: float = 2.0, *, cancellation_requested: Callable[[], bool] | None = None
    ) -> set[str]: ...

    def get_param(self, param_name: str, default: float = 0.0) -> float: ...

    def clear_parameters(self) -> None: ...


class FlightControllerCommandsProtocol(Protocol):  # pylint: disable=too-many-public-methods
    """
    Protocol for flight controller command execution.

    Note: Commands manager queries params_manager for parameter values
    rather than caching references, ensuring fresh data.

    Dependencies:
        Required at construction:
            - params_manager: FlightControllerParamsProtocol (to query parameter values)
            - connection_manager: FlightControllerConnectionProtocol (to access master)
    """

    # Class constants exposed for testing
    COMMAND_ACK_TIMEOUT: float
    BATTERY_STATUS_CACHE_TIME: float
    BATTERY_STATUS_TIMEOUT: float

    def send_command_and_wait_ack(  # pylint: disable=too-many-arguments, too-many-positional-arguments
        self,
        command: int,
        param1: float,
        param2: float,
        param3: float,
        param4: float,
        param5: float,
        param6: float,
        param7: float,
        timeout: float,
    ) -> tuple[bool, str]: ...

    def reboot_to_bootloader(self) -> tuple[bool, str]: ...

    def reset_all_parameters_to_default(self, *, target: tuple[int, int] | None = None) -> tuple[bool, str]: ...

    def test_motor(
        self, test_sequence_nr: int, motor_letters: str, motor_output_nr: int, throttle_percent: int, timeout_seconds: int
    ) -> tuple[bool, str]: ...

    def test_all_motors(self, nr_of_motors: int, throttle_percent: int, timeout_seconds: int) -> tuple[bool, str]: ...

    def test_motors_in_sequence(
        self, start_motor: int, motor_count: int, throttle_percent: int, timeout_seconds: int
    ) -> tuple[bool, str]: ...

    def stop_all_motors(self) -> tuple[bool, str]: ...

    def set_flight_mode(self, custom_mode: int) -> tuple[bool, str]: ...

    def request_servo_output_messages(self, interval_microseconds: int) -> tuple[bool, str]: ...

    def start_accel_calibration_simple(self) -> tuple[bool, str]: ...

    def start_accel_calibration_level(self) -> tuple[bool, str]: ...

    def poll_accel_calibration_level(self) -> tuple[bool, str] | None: ...

    def abort_level_calibration(self) -> None: ...

    def send_accel_calibration_full_start(self) -> tuple[bool, str]: ...

    def poll_accel_cal_vehicle_pos(self) -> int | None: ...

    def confirm_accel_vehicle_pos(self, position: int) -> tuple[bool, str]: ...

    def poll_scaled_imu(self) -> tuple[float, float, float] | None: ...

    def request_scaled_imu_messages(self, interval_microseconds: int) -> tuple[bool, str]: ...

    def request_rc_receiver_messages(self, interval_microseconds: int) -> tuple[bool, str]: ...

    def get_message_interval(self, message_id: int) -> int | None: ...

    def set_message_interval(self, message_id: int, interval_microseconds: int) -> tuple[bool, str, bool]: ...

    def request_periodic_battery_status(self, interval_microseconds: int) -> tuple[bool, str]: ...

    def get_battery_statuses(self) -> tuple[dict[int, tuple[float, float]] | None, str]: ...

    def get_voltage_thresholds(self) -> tuple[float, float]: ...

    def is_battery_monitoring_enabled(self) -> bool: ...

    def get_frame_info(self) -> tuple[int, int]: ...

    def start_compass_calibration(self) -> tuple[bool, str]: ...

    def cancel_compass_calibration(self) -> tuple[bool, str]: ...

    def get_compass_calibration_progress(self) -> list["CompassCalibrationUpdate"]: ...


class FlightControllerFilesProtocol(Protocol):
    """
    Protocol for flight controller file operations.

    Dependencies:
        Required at construction:
            - connection_manager: FlightControllerConnectionProtocol (to access master and info)
    """

    def upload_file(
        self, local_filename: str, remote_filename: str, progress_callback: Callable[[int, int], None] | None
    ) -> bool: ...

    def download_last_flight_log(
        self, local_filename: str, progress_callback: Callable[[int, int], None] | None
    ) -> "LastLogDownloadResult": ...

    def list_remote_files(
        self,
        remote_directory: str = "/APM/LOGS/",
    ) -> list["FlightControllerLogFile"] | None: ...

    def download_remote_file(
        self,
        remote_path: str,
        local_filename: str,
        progress_callback: Callable[[int, int], None] | None,
    ) -> bool: ...

    def verify_remote_file(self, remote_path: str, local_filename: str) -> bool | None: ...

    def check_file_upload(self, remote_path: str, local_filename: str) -> FileUploadCheckStatus: ...

    def upload_file_if_needed(
        self,
        local_filename: str,
        remote_filename: str,
        progress_callback: Callable[[int, int], None] | None,
    ) -> FileUploadResult: ...

    def make_remote_directory(self, remote_directory: str) -> bool: ...

    def delete_remote_path(self, remote_path: str, is_directory: bool = False) -> bool: ...

    def rename_remote_path(self, remote_path: str, new_remote_path: str) -> bool: ...
