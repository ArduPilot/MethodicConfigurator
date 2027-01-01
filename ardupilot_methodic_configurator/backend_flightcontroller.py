"""
Flight controller interface.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2024-2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

# The facade coordinates the controller's connection and firmware lifecycles.
# pylint: disable=too-many-lines

from argparse import ArgumentParser
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from functools import partial
from logging import debug as logging_debug
from logging import info as logging_info
from logging import warning as logging_warning
from os import path as os_path
from pathlib import Path
from time import monotonic as time_monotonic
from time import sleep as time_sleep
from typing import TYPE_CHECKING, Any, cast

from pymavlink import mavutil
from pymavlink.dialects.v20 import ardupilotmega as mavlink
from serial.serialutil import SerialException
from serial.tools.list_ports_common import ListPortInfo

from ardupilot_methodic_configurator import _
from ardupilot_methodic_configurator.argparse_check_range import CheckRange
from ardupilot_methodic_configurator.backend_filesystem_program_settings import ProgramSettings
from ardupilot_methodic_configurator.backend_flightcontroller_bootloader import (
    CancellationRequested,
    ConfirmationRequested,
    DeviceResolver,
    FlightControllerBootloaderBackend,
    ProgressCallback,
    SerialDeviceIdentity,
    SerialFactory,
    capture_serial_device_identity,
    has_stable_bootloader_device_identity,
    report_progress_safely,
    resolve_bootloader_application_device,
    resolve_bootloader_device,
    resolve_bootloader_upload_device,
)
from ardupilot_methodic_configurator.backend_flightcontroller_commands import (
    CompassCalibrationUpdate,
    FlightControllerCommands,
)
from ardupilot_methodic_configurator.backend_flightcontroller_connection import (
    DEFAULT_BAUDRATE,
    DEVICE_FC_PARAM_FROM_FILE,
    SUPPORTED_BAUDRATES,
    FlightControllerConnection,
    is_network_endpoint,
)
from ardupilot_methodic_configurator.backend_flightcontroller_files import (
    FlightControllerFiles,
    FlightControllerLogFile,
    LastLogDownloadResult,
)
from ardupilot_methodic_configurator.backend_flightcontroller_params import FlightControllerParams
from ardupilot_methodic_configurator.backend_flightcontroller_protocols import (
    FileUploadCheckStatus,
    FileUploadResult,
    FlightControllerCommandsProtocol,
    FlightControllerConnectionProtocol,
    FlightControllerFilesProtocol,
    FlightControllerParamsProtocol,
    MavlinkConnection,
)
from ardupilot_methodic_configurator.data_model_firmware_upload import (
    BootloaderInfo,
    FirmwareBootloaderEntryUnconfirmedError,
    FirmwareBootloaderRecoveryError,
    FirmwareConfirmationError,
    FirmwareConnectionError,
    FirmwareIdentityError,
    FirmwareImage,
    FirmwareReconnectError,
    FirmwareUploadCancelledError,
    UploadStage,
    parse_apj_board_id,
    verify_expected_firmware_digest,
    verify_reconnected_firmware,
)
from ardupilot_methodic_configurator.data_model_flightcontroller_info import FlightControllerInfo, autopilot_request_target
from ardupilot_methodic_configurator.data_model_par_dict import ParDict

if TYPE_CHECKING:
    from pymavlink.dialects.v20.ardupilotmega import MAVLink_autopilot_version_message

DEFAULT_REBOOT_TIME: int = 8
FIRMWARE_RECONNECT_RESOLVE_TIMEOUT: float = 15.0


@dataclass(frozen=True)
class _PendingAutopilotAddress:
    """Track a requested address change until it takes effect at reboot."""

    master: MavlinkConnection
    previous: tuple[int, int]
    expected: tuple[int, int]
    factory_reset: bool = False


class _BootloaderEntryCoordinator:  # pylint: disable=too-few-public-methods
    """Enter bootloader mode and release the active MAVLink connection."""

    def __init__(
        self,
        master_getter: Callable[[], MavlinkConnection | None],
        reboot: Callable[[], tuple[bool, str]],
        disconnect: Callable[[], None],
        sleep: Callable[[float], None],
    ) -> None:
        self._master_getter = master_getter
        self._reboot = reboot
        self._disconnect = disconnect
        self._sleep = sleep
        self.entered = False

    def __call__(self) -> None:
        if self._master_getter() is None:
            msg = _("flight-controller connection was lost before bootloader entry")
            raise FirmwareConnectionError(msg)
        try:
            accepted, error_message = self._reboot()
        except FirmwareBootloaderEntryUnconfirmedError as exc:
            # The reboot may have removed the MAVLink port before its ACK arrived.
            # Discovery is bound to the captured USB identity and flash still needs
            # board validation and the user's separate confirmation.
            logging_debug("%s; checking the controller's bootloader", exc)
        else:
            if not accepted:
                msg = _("flight controller rejected bootloader entry: {error}").format(error=error_message)
                raise FirmwareConnectionError(msg)
        self.entered = True
        self._sleep(0.3)  # Allow the MAVLink frame to leave before releasing the port.
        self._disconnect()


class _BootloaderOnlyRules:
    """Upload rules that differ when the board already answers in its bootloader and has no MAVLink master."""

    def __init__(self, active: bool) -> None:
        self.active = active

    def upload_resolver(self, board_id: int) -> DeviceResolver:
        """Allow a USB serial change only when entering the bootloader from MAVLink."""
        if self.active:
            return resolve_bootloader_device
        return partial(resolve_bootloader_upload_device, expected_board_id=board_id)

    def application_resolver(self, board_id: int) -> DeviceResolver:
        """Allow a USB serial change only when the upload starts in the bootloader."""
        if self.active:
            return partial(resolve_bootloader_application_device, expected_board_id=board_id)
        return resolve_bootloader_device

    def releases_link(self, *, bootloader_rebooted: bool) -> bool:
        """Return whether the failed upload rebooted the board out of its bootloader, ending the connection's purpose."""
        return self.active and bootloader_rebooted


class _BootloaderReconnector:  # pylint: disable=too-few-public-methods
    """Resolve and reconnect the flight controller after bootloader reboot."""

    def __init__(  # pylint: disable=too-many-arguments,too-many-positional-arguments
        self,
        device: str,
        identity: SerialDeviceIdentity | None,
        active_baudrate: Callable[[], int],
        resolve_device: DeviceResolver,
        connect: Callable[[str, int], str],
        clock: Callable[[], float],
        sleep: Callable[[float], None],
    ) -> None:
        self._device = device
        self._identity = identity
        self._active_baudrate = active_baudrate
        self._resolve_device = resolve_device
        self._connect = connect
        self._clock = clock
        self._sleep = sleep

    def __call__(self) -> str:
        deadline = self._clock() + FIRMWARE_RECONNECT_RESOLVE_TIMEOUT
        last_error = ""
        while self._clock() < deadline:
            try:
                reconnect_device = self._resolve_device(self._device, self._identity)
            except OSError as exc:
                last_error = str(exc)
                self._sleep(0.1)
                continue
            # ``connect`` reports transient failures as strings rather than
            # raising, so keep retrying until the deadline is exhausted.
            connect_error = self._connect(reconnect_device, self._active_baudrate())
            if not connect_error:
                return ""
            last_error = connect_error
            self._sleep(0.1)
        return _("cannot resolve the flight-controller serial device: {error}").format(error=last_error)


# Re-export constants for backwards compatibility
__all__ = [
    "DEFAULT_BAUDRATE",
    "DEFAULT_REBOOT_TIME",
    "DEVICE_FC_PARAM_FROM_FILE",
    "SUPPORTED_BAUDRATES",
    "FlightController",
    "FlightControllerInfo",
    "ParDict",
]


class FlightController:  # pylint: disable=too-many-public-methods,too-many-instance-attributes
    """
    Facade for flight controller operations using delegation pattern.

    This class delegates to specialized managers for different concerns:
    - Connection operations → FlightControllerConnection (connection_manager)
    - Parameter operations → FlightControllerParams (params_manager)
    - Command execution → FlightControllerCommands (commands_manager)
    - File operations → FlightControllerFiles (files_manager)

    The connection manager is the single source of truth for connection state
    (master, comport, info). Other managers query the connection manager for
    current state rather than caching it.

    Properties (delegated to managers):
        master: MAVLink connection object (delegates to connection_manager)
        comport: Current serial/network port (delegates to connection_manager)
        comport_device: Device string of current port (delegates to connection_manager)
        info: Flight controller metadata (delegates to connection_manager)
        fc_parameters: Parameter dictionary (delegates to params_manager)
        reboot_time: Time to wait after reboot before reconnecting
        baudrate: Default baud rate for serial connections

    Note on Manager Creation Order:
        Managers must be created in this order due to dependencies:
        1. FlightControllerInfo (shared state object)
        2. FlightControllerConnection (owns master, comport, info)
        3. FlightControllerParams (depends on connection_manager)
        4. FlightControllerCommands (depends on params_manager and connection_manager)
        5. FlightControllerFiles (depends on connection_manager)

    """

    def __init__(  # noqa: PLR0913, PLR0917 # pylint: disable=too-many-arguments, too-many-positional-arguments
        self,
        reboot_time: int = DEFAULT_REBOOT_TIME,
        baudrate: int = DEFAULT_BAUDRATE,
        network_ports: list[str] | None = None,
        info: FlightControllerInfo | None = None,
        connection_manager: FlightControllerConnectionProtocol | None = None,
        params_manager: FlightControllerParamsProtocol | None = None,
        commands_manager: FlightControllerCommandsProtocol | None = None,
        files_manager: FlightControllerFilesProtocol | None = None,
        progress_callback: Callable[[int, int], None] | None = None,
        sleep: Callable[[float], None] | None = None,
        clock: Callable[[], float] | None = None,
    ) -> None:
        """
        Initialize the FlightController communication object.

        Args:
            reboot_time: Time to wait after reboot before reconnecting
            baudrate: Default baud rate for serial connections
            network_ports: Optional list of network ports to try
            info: Optional FlightControllerInfo instance (for dependency injection in tests)
            connection_manager: Optional connection manager (for dependency injection in tests)
            params_manager: Optional params manager (for dependency injection in tests)
            commands_manager: Optional commands manager (for dependency injection in tests)
            files_manager: Optional files manager (for dependency injection in tests)
            progress_callback: Optional callback function for displaying initialization progress.
                             If None, no progress updates are shown. Signature: callback(current, total)
                             Used to provide user feedback during component initialization phases
            sleep: Optional delay function used by reset and firmware-upload recovery workflows.
            clock: Optional monotonic clock used by firmware-upload reconnection retries.

        Note:
            If not provided, managers are created in dependency order:
            info → connection_manager → params_manager → commands_manager → files_manager
            All managers require their dependencies to be created first.

        """
        # warn people about ModemManager which interferes badly with ArduPilot
        if os_path.exists("/usr/sbin/ModemManager"):
            logging_warning(_("You should uninstall ModemManager as it conflicts with ArduPilot"))

        if progress_callback:
            progress_callback(5, 100)

        self._reboot_time = reboot_time
        self._pending_system_id: _PendingAutopilotAddress | None = None
        self._address_listeners: set[Callable[[str, tuple[int, int], tuple[int, int]], None]] = set()
        self._requested_address_listeners: set[Callable[[str, tuple[int, int], tuple[int, int]], None]] = set()
        self._sleep = time_sleep if sleep is None else sleep
        self._clock = time_monotonic if clock is None else clock
        self._network_ports = network_ports if network_ports is not None else FlightControllerConnection.DEFAULT_NETWORK_PORTS

        if progress_callback:
            progress_callback(10, 100)

        # Component managers (delegation pattern with dependency injection support)
        # If managers are provided via DI, use them; otherwise create default instances
        # Connection manager is created first as it owns master, comport, and info (accessed via properties)
        # Share the same FlightControllerInfo instance across all managers
        _info = info or FlightControllerInfo()

        if progress_callback:
            progress_callback(20, 100)

        self._connection_manager: FlightControllerConnectionProtocol = connection_manager or FlightControllerConnection(
            info=_info, baudrate=baudrate, network_ports=self._network_ports
        )

        if progress_callback:
            progress_callback(35, 100)

        self._params_manager: FlightControllerParamsProtocol = params_manager or FlightControllerParams(
            connection_manager=self._connection_manager,
            fc_parameters=None,  # Let params_manager create its own fc_parameters dict
        )

        if progress_callback:
            progress_callback(50, 100)

        self._commands_manager: FlightControllerCommandsProtocol = cast(
            "FlightControllerCommandsProtocol",
            commands_manager
            or FlightControllerCommands(
                params_manager=self._params_manager,
                connection_manager=self._connection_manager,
            ),
        )

        if progress_callback:
            progress_callback(65, 100)

        self._files_manager: FlightControllerFilesProtocol = files_manager or FlightControllerFiles(
            connection_manager=self._connection_manager
        )

        if progress_callback:
            progress_callback(80, 100)

        # Discover available connections
        self.discover_connections(progress_callback=progress_callback)

    @property
    def master(self) -> MavlinkConnection | None:
        """Get the MAVLink connection - delegates to connection manager."""
        return self._connection_manager.master

    def set_master_for_testing(self, value: MavlinkConnection | None) -> None:
        """
        Set the MAVLink connection - FOR TESTING PURPOSES ONLY.

        **WARNING: This is a testing-only method.**

        This method delegates to the connection manager's set_master_for_testing()
        which properly initializes connection state. While still a testing hack,
        this is better than direct property assignment as it allows the connection
        manager to maintain state consistency.

        **NEVER use this method in production code - use connect() instead.**

        Args:
            value: The MAVLink connection object or None

        Note:
            See ARCHITECTURE.md for details on testing patterns and architectural
            violations.

        """
        self._connection_manager.set_master_for_testing(value)

    @property
    def comport(self) -> mavutil.SerialPort | ListPortInfo | None:
        """Get the current comport - delegates to connection manager."""
        return self._connection_manager.comport

    @property
    def comport_device(self) -> str:
        """Get the current comport device string - delegates to connection manager (single source of truth)."""
        return self._connection_manager.comport_device

    @property
    def bootloader_only(self) -> bool:
        """True when only the bootloader answered; the connection has no MAVLink master and can only flash firmware."""
        return self._connection_manager.bootloader_only

    @property
    def has_firmware_link(self) -> bool:
        """True for a MAVLink connection or a bootloader-only serial connection."""
        return self.master is not None or self.bootloader_only

    @property
    def can_flash_firmware(self) -> bool:
        """True when the link is a directly-addressable serial device, never a network endpoint."""
        device = self.comport_device
        return self.has_firmware_link and self.comport is not None and bool(device) and not is_network_endpoint(device)

    @property
    def info(self) -> FlightControllerInfo:
        """
        Get flight controller info - delegates to connection manager (single source of truth).

        Note: Connection manager is the sole mutator of this object to maintain consistency.
        """
        return self._connection_manager.info

    @property
    def reboot_time(self) -> int:
        """Get the reboot time setting."""
        return self._reboot_time

    @property
    def baudrate(self) -> int:
        """Get the baudrate setting - delegates to connection manager."""
        return self._connection_manager.baudrate

    @property
    def active_baudrate(self) -> int:
        """Baud rate used by the current connection, including a user override."""
        return self._connection_manager.active_baudrate

    @property
    def PARAM_FETCH_POLL_DELAY(self) -> float:  # noqa: N802 # pylint: disable=invalid-name
        """Get parameter fetch poll delay - delegates to params manager."""
        return self._params_manager.PARAM_FETCH_POLL_DELAY

    @property
    def BATTERY_STATUS_CACHE_TIME(self) -> float:  # noqa: N802 # pylint: disable=invalid-name
        """Get battery status cache time - delegates to commands manager."""
        return self._commands_manager.BATTERY_STATUS_CACHE_TIME

    @property
    def BATTERY_STATUS_TIMEOUT(self) -> float:  # noqa: N802 # pylint: disable=invalid-name
        """Get battery status timeout - delegates to commands manager."""
        return self._commands_manager.BATTERY_STATUS_TIMEOUT

    @property
    def COMMAND_ACK_TIMEOUT(self) -> float:  # noqa: N802 # pylint: disable=invalid-name
        """Get command acknowledgment timeout - delegates to commands manager."""
        return self._commands_manager.COMMAND_ACK_TIMEOUT

    @property
    def fc_parameters(self) -> dict[str, float]:
        """Get flight controller parameters - delegates to params manager."""
        return self._params_manager.fc_parameters

    @fc_parameters.setter
    def fc_parameters(self, value: dict[str, float]) -> None:
        """Replace the cache with an imported parameter snapshot."""
        self._params_manager.fc_parameters = value
        self._params_manager.download_complete = bool(value)

    @property
    def parameter_download_complete(self) -> bool:
        """Whether the cache contains a full snapshot, including after a reconnect."""
        return self._params_manager.download_complete

    def reset_and_reconnect(
        self,
        progress_callback: Callable[[int, int], None] | None = None,
        extra_sleep_time: int | None = None,
        *,
        target: tuple[int, int] | None = None,
    ) -> str:
        """
        Reset the flight controller and reconnect.

        Args:
            progress_callback: Callback for reset and reconnect progress stages.
            extra_sleep_time (int, optional): The time in seconds to wait before reconnecting.
            target: Optional destination already used for the factory erase.

        """
        master = self.master
        if master is None:
            logging_warning(_("Cannot reset flight controller: not connected"))
            return ""
        connection_baudrate = self.active_baudrate
        expected_uid = self.info.hw_unique_id
        # Param1 requests an autopilot reboot. The remaining command parameters are unused.
        if target is None:
            target = autopilot_request_target(self.info, master)
        pending = self._pending_system_id
        if pending is not None and (pending.master is not master or pending.previous != target):
            pending = None
        expected_target = pending.expected if pending is not None else target
        reboot_parameters = (1, 0, 0, 0, 0, 0, 0)
        master.mav.command_long_send(
            *target,
            mavlink.MAV_CMD_PREFLIGHT_REBOOT_SHUTDOWN,
            0,  # confirmation
            *reboot_parameters,
        )
        logging_info(_("Reset command sent to ArduPilot."))
        self._sleep(0.3)  # Short delay for command to be sent

        self.disconnect()

        if extra_sleep_time is None or extra_sleep_time < 0:
            extra_sleep_time = 0

        sleep_time = self._reboot_time + extra_sleep_time
        for elapsed_seconds in range(sleep_time + 1):
            if progress_callback:
                # Keep the UI responsive while the controller reboots.  The reset
                # phase occupies 10-30% of the shared restart progress indicator.
                reset_progress = 10 + int(20 * elapsed_seconds / max(1, sleep_time))
                progress_callback(reset_progress, 100)
            if elapsed_seconds < sleep_time:
                self._sleep(1)

        # Reconnect to the flight controller
        error = self.create_connection_with_retry(
            progress_callback=None,
            baudrate=connection_baudrate,
            reconnect_progress_callback=progress_callback,
            is_reconnect=True,
            expected_target=expected_target,
            expected_uid=expected_uid,
        )
        if not error and pending is not None and expected_uid and self.info.hw_unique_id == expected_uid:
            current = autopilot_request_target(self.info, self.master)
            # A factory erase can restore an OEM system ID even when its default was unavailable.
            if current == expected_target or pending.factory_reset:
                self._notify_autopilot_address_change(expected_uid, target, current)
        return error

    def observe_autopilot_address_changes(
        self, listener: Callable[[str, tuple[int, int], tuple[int, int]], None]
    ) -> Callable[[], None]:
        """Subscribe to verified address changes and return a callback that unsubscribes."""
        self._address_listeners.add(listener)
        return lambda: self._address_listeners.discard(listener)

    def observe_requested_autopilot_address_changes(
        self, listener: Callable[[str, tuple[int, int], tuple[int, int]], None]
    ) -> Callable[[], None]:
        """Subscribe to requested addresses, which still require hardware verification."""
        self._requested_address_listeners.add(listener)
        return lambda: self._requested_address_listeners.discard(listener)

    def _notify_autopilot_address_change(self, uid: str, previous: tuple[int, int], current: tuple[int, int]) -> None:
        """Notify listeners after a requested change has been verified."""
        if previous != current:
            for listener in tuple(self._address_listeners):
                listener(uid, previous, current)

    def discover_connections(
        self,
        progress_callback: Callable[[int, int], None] | None = None,
        preserved_connections: Sequence[str] | None = None,
    ) -> None:
        """Discover available connections - delegates to connection manager."""
        self._connection_manager.discover_connections(
            progress_callback=progress_callback, preserved_connections=preserved_connections
        )

    def start_gcs_heartbeat(self) -> None:
        """Enable periodic GCS heartbeats for the remaining lifetime of this connection."""
        self._connection_manager.start_gcs_heartbeat()

    def disconnect(self) -> None:
        """Close the connection to the flight controller - delegates to connection manager."""
        self._pending_system_id = None
        self._connection_manager.disconnect()
        # Clear parameter cache via params manager
        self._params_manager.clear_parameters()

    def upload_apj_firmware(  # pylint: disable=too-many-arguments,too-many-locals
        self,
        path: Path,
        *,
        bootloader_baudrate: int = 115200,
        bootloader_timeout: float = 2.0,
        full_erase: bool = False,
        expected_firmware_sha256: str | None = None,
        serial_factory: SerialFactory | None = None,
        cancellation_requested: CancellationRequested | None = None,
        confirmation_requested: ConfirmationRequested | None = None,
        progress_callback: ProgressCallback | None = None,
    ) -> BootloaderInfo:
        """
        Flash an APJ through the active direct serial connection and reconnect.

        This synchronous facade operation is intended for a worker thread.  It is
        deliberately unavailable without the current MAVLink connection and its
        directly-addressable serial device, so a UDP/TCP connection cannot be used
        accidentally for bootloader flashing.
        """
        device = self.comport_device
        if not self.can_flash_firmware:
            msg = _("firmware upload requires an active direct serial flight-controller connection")
            raise FirmwareConnectionError(msg)
        if confirmation_requested is None:
            msg = _("firmware upload requires explicit confirmation before entering the bootloader")
            raise FirmwareConfirmationError(msg)
        connected_board_id = parse_apj_board_id(self.info.apj_board_id)
        if connected_board_id is None:
            msg = _("firmware upload requires the connected flight controller APJ board_id")
            raise FirmwareConnectionError(msg)
        bootloader_only = _BootloaderOnlyRules(self.bootloader_only)
        device_identity = (
            self._connection_manager.bootloader_device_identity
            if bootloader_only.active
            else capture_serial_device_identity(device)
        )
        # A bootloader-only board is already in the bootloader: rebooting it would only drop the serial link
        entry = (
            None
            if bootloader_only.active
            else _BootloaderEntryCoordinator(
                lambda: self.master,
                self._commands_manager.reboot_to_bootloader,
                self.disconnect,
                self._sleep,
            )
        )
        reconnector = _BootloaderReconnector(
            device,
            device_identity,
            lambda: getattr(self._connection_manager, "active_baudrate", self.baudrate),
            bootloader_only.application_resolver(connected_board_id),
            lambda reconnect_device, baudrate: self._connection_manager.connect(
                reconnect_device, log_errors=False, baudrate=baudrate
            ),
            self._clock,
            self._sleep,
        )

        backend_kwargs: dict[str, Any] = {
            "timeout": bootloader_timeout,
            "enter_bootloader": entry,
            "device_resolver": bootloader_only.upload_resolver(connected_board_id),
            "device_identity": device_identity,
            "sleep": self._sleep,
        }
        if serial_factory is not None:
            backend_kwargs["serial_factory"] = serial_factory
        backend = FlightControllerBootloaderBackend(
            device,
            bootloader_baudrate,
            **backend_kwargs,
        )
        image = backend.inspect_firmware(path)
        if expected_firmware_sha256 is None:
            msg = _("firmware upload requires a trusted SHA-256 for the selected APJ payload")
            raise FirmwareConfirmationError(msg)
        verify_expected_firmware_digest(image, expected_firmware_sha256)
        if not has_stable_bootloader_device_identity(device, device_identity):
            msg = _("firmware upload requires a stable USB serial number or USB location")
            raise FirmwareConnectionError(msg)
        previous_parameters = self.fc_parameters.copy(), self.parameter_download_complete
        report_progress_safely(progress_callback, UploadStage.ENTERING_BOOTLOADER, 0, 1)
        try:
            info = backend.upload(
                image,
                full_erase=full_erase,
                cancellation_requested=cancellation_requested,
                confirmation_requested=confirmation_requested,
                progress_callback=progress_callback,
                connected_board_id=connected_board_id,
            )
        except Exception as exc:
            if bootloader_only.releases_link(bootloader_rebooted=backend.bootloader_rebooted):
                self.disconnect()
                raise
            self._recover_after_firmware_upload_abort(
                exc,
                bootloader_entered=entry is not None and entry.entered,
                bootloader_rebooted=backend.bootloader_rebooted,
                reconnect=reconnector,
                connected_board_id=connected_board_id,
                previous_parameters=previous_parameters,
            )
            raise
        return self._reconnect_after_flash(reconnector, image, progress_callback, info)

    def _reconnect_after_flash(
        self,
        reconnector: Callable[[], str],
        image: FirmwareImage,
        progress_callback: ProgressCallback | None,
        info: BootloaderInfo,
    ) -> BootloaderInfo:
        """Reconnect after a successful flash and require the new firmware to match the selected image."""
        # The bootloader link is gone even if the application port never resolves.
        # A flashed image also invalidates every cached parameter.
        if self.bootloader_only:
            self.disconnect()
        else:
            self._params_manager.clear_parameters()
        report_progress_safely(progress_callback, UploadStage.RECONNECTING, 0, 1)
        reconnect_error = reconnector()
        if reconnect_error:
            msg = _(
                "firmware was written and verified, but the flight controller could not be reconnected automatically: "
                "{error}. Reconnect it manually before continuing."
            ).format(error=reconnect_error)
            raise FirmwareReconnectError(msg)
        try:
            verify_reconnected_firmware(image, board_id=self.info.apj_board_id)
        except FirmwareIdentityError:
            self.disconnect()
            raise
        self._remember_successful_connection()
        report_progress_safely(progress_callback, UploadStage.RECONNECTING, 1, 1)
        return info

    def _recover_after_firmware_upload_abort(  # pylint: disable=too-many-arguments
        self,
        error: Exception,
        *,
        bootloader_entered: bool,
        bootloader_rebooted: bool,
        reconnect: Callable[[], str],
        connected_board_id: int,
        previous_parameters: tuple[dict[str, float], bool],
    ) -> None:
        """Recover only a safely rebooted board; restore cached parameters only after safe cancellation."""
        if isinstance(error, FirmwareBootloaderRecoveryError):
            # A held bootloader without a successful reboot cannot return to MAVLink.
            return
        if not bootloader_entered or not bootloader_rebooted:
            return
        recovery_error = reconnect()
        if recovery_error:
            logging_warning(_("Unable to reconnect after safe firmware-upload abort: %s"), recovery_error)
            if isinstance(error, FirmwareUploadCancelledError):
                msg = _("Firmware upload was cancelled, but reconnection failed: {error}. Restart AMC to reconnect.").format(
                    error=recovery_error
                )
                raise FirmwareConnectionError(msg) from error
            return
        # No erase occurred. The supplied reconnector is bound to the original
        # USB identity; the returned board ID must also match before reusing state.
        if self.info.apj_board_id != str(connected_board_id):
            self.disconnect()
            if isinstance(error, FirmwareUploadCancelledError):
                msg = _("The reconnected board does not match the controller before cancellation. Restart AMC.")
                raise FirmwareIdentityError(msg) from error
            return
        self._remember_successful_connection()
        if isinstance(error, FirmwareUploadCancelledError):
            parameters, complete = previous_parameters
            self.fc_parameters.update(parameters)
            self._params_manager.download_complete = complete

    @property
    def banner_text_buffer(self) -> list[str]:
        """Return the most recently received FC banner text."""
        return self._connection_manager.banner_text_buffer

    @property
    def status_text_buffer(self) -> list[str]:
        """Return recent FC STATUSTEXT messages."""
        return self._connection_manager.status_text_buffer

    @property
    def status_text_display_buffer(self) -> list[str]:
        """Return recent FC STATUSTEXT messages newest first with local arrival times."""
        return self._connection_manager.status_text_display_buffer

    def poll_status_text(self) -> list[str]:
        """Refresh diagnostics while the caller exclusively owns the idle connection."""
        return self._connection_manager.poll_status_text()

    def add_connection(self, connection_string: str) -> bool:
        """Add a new connection to the list of available connections - delegates to connection manager."""
        return self._connection_manager.add_connection(connection_string)

    # Testing-only methods (protected methods exposed for SITL integration tests)
    def _detect_vehicles_from_heartbeats(self, timeout: int) -> dict[tuple[int, int], Any]:
        """Detect vehicles from heartbeats - delegates to connection manager (testing only)."""
        return self._connection_manager._detect_vehicles_from_heartbeats(timeout)  # noqa: SLF001 # pylint: disable=protected-access

    def _extract_firmware_type_from_banner(self, banner_msgs: list[str], os_custom_version_index: int | None) -> str:
        """Extract firmware type from banner - delegates to connection manager (testing only)."""
        return self._connection_manager._extract_firmware_type_from_banner(  # noqa: SLF001 # pylint: disable=protected-access
            banner_msgs, os_custom_version_index
        )

    def _extract_chibios_version_from_banner(self, banner_msgs: list[str]) -> tuple[str, int | None]:
        """Extract ChibiOS version from banner - delegates to connection manager (testing only)."""
        return self._connection_manager._extract_chibios_version_from_banner(banner_msgs)  # noqa: SLF001 # pylint: disable=protected-access

    def _select_supported_autopilot(self, detected_vehicles: dict[tuple[int, int], Any]) -> str:
        """Select supported autopilot from detected vehicles - delegates to connection manager (testing only)."""
        return self._connection_manager._select_supported_autopilot(detected_vehicles)  # noqa: SLF001 # pylint: disable=protected-access

    def _populate_flight_controller_info(self, m: "MAVLink_autopilot_version_message") -> None:
        """Populate flight controller info from autopilot version - delegates to connection manager (testing only)."""
        self._connection_manager._populate_flight_controller_info(m)  # noqa: SLF001 # pylint: disable=protected-access

    def _retrieve_autopilot_version_and_banner(self, timeout: int) -> str:
        """Retrieve autopilot version and banner - delegates to connection manager (testing only)."""
        return self._connection_manager._retrieve_autopilot_version_and_banner(timeout)  # noqa: SLF001 # pylint: disable=protected-access

    def connect(  # pylint: disable=too-many-arguments
        self,
        device: str,
        progress_callback: Callable[[int, int], None] | None = None,
        log_errors: bool = True,
        baudrate: int | None = None,
        *,
        allow_bootloader: bool = False,
        expected_target: tuple[int, int] | None = None,
        expected_uid: str = "",
    ) -> str:
        """
        Establishes a MAVLink connection to the FlightController - delegates to connection manager.

        Args:
            device (str): The connection string to the flight controller. If an empty string
                        is provided, the method attempts to auto-detect a serial port.
            progress_callback (callable, optional): A callback function to report the progress
                                                    of the connection attempt. Default is None.
            log_errors: log errors
            baudrate (int, optional): The baudrate to use for the connection. If None,
                                    uses the default baudrate from initialization.
            allow_bootloader: Only for firmware upload. Also accept a serial port that answers just
                with the bootloader. Such a connection has no MAVLink master (see bootloader_only),
                can only flash firmware, and is never remembered as the last successful connection.
            expected_target: Restrict heartbeat selection on the specified device.
            expected_uid: Require the original controller's hardware identity.

        Returns:
            str: An error message if the connection fails, otherwise an empty string indicating
                a successful connection.

        """
        if not device:
            try:
                previous = ProgramSettings.get_last_successful_connection()
            except OSError as exc:
                logging_warning("Could not read last successful connection: %s", exc)
                previous = None
            # Only probe unprefixed serial devices and UDP transports. TCP and WebSocket
            # setup can block beyond the heartbeat timeout, including during the upgrade.
            if previous and (":" not in previous[0] or previous[0].startswith(("udp:", "udpin:", "udpout:", "udpbcast:"))):
                error = self._connection_manager.connect(
                    device=previous[0],
                    progress_callback=progress_callback,
                    log_errors=False,
                    baudrate=previous[1],
                    timeout=FlightControllerConnection.CONNECTION_RETRY_TIMEOUT,
                )
                if not error:
                    return ""

        error = self._connection_manager.connect(
            device=device,
            progress_callback=progress_callback,
            log_errors=log_errors,
            baudrate=baudrate,
            allow_bootloader=allow_bootloader,
            expected_target=expected_target,
            expected_uid=expected_uid,
        )
        if not error:
            self._remember_successful_connection(device)
        return error

    def _remember_successful_connection(self, device: str = "") -> None:
        """Save the active MAVLink connection for startup."""
        connected_device = self.comport_device
        if connected_device and connected_device != DEVICE_FC_PARAM_FROM_FILE and device != "none" and self.master is not None:
            try:
                ProgramSettings.store_last_successful_connection(device or connected_device, self.active_baudrate)
            except OSError as exc:
                logging_warning("Could not save last successful connection: %s", exc)

    def create_connection_with_retry(  # pylint: disable=too-many-arguments, too-many-positional-arguments
        self,
        progress_callback: Callable[[int, int], None] | None,
        retries: int = 3,
        timeout: int = 5,
        baudrate: int = DEFAULT_BAUDRATE,
        log_errors: bool = True,
        reconnect_progress_callback: Callable[[int, int], None] | None = None,
        is_reconnect: bool = False,
        expected_target: tuple[int, int] | None = None,
        expected_uid: str = "",
    ) -> str:
        """
        Attempts to create a connection to the flight controller - delegates to connection manager.

        Args:
            progress_callback: A callback function to report progress
            retries: The number of retries before giving up
            timeout: The timeout in seconds for each connection attempt
            baudrate: The baud rate for the connection
            log_errors: Whether to log errors
            reconnect_progress_callback: Optional callback for reset/reconnect progress stages.
            is_reconnect: Use reconnect retry behavior even without a UI callback.
            expected_target: Restrict discovery to the rebooted controller when known.
            expected_uid: Verify the original controller's hardware identity before reconnecting.

        Returns:
            str: An error message if connection fails, otherwise empty string

        """
        return self._connection_manager.create_connection_with_retry(
            progress_callback=progress_callback,
            retries=retries,
            timeout=timeout,
            baudrate=baudrate,
            log_errors=log_errors,
            reconnect_progress_callback=reconnect_progress_callback,
            is_reconnect=is_reconnect,
            expected_target=expected_target,
            expected_uid=expected_uid,
        )

    @staticmethod
    def get_serial_ports() -> list[ListPortInfo]:
        """Get all available serial ports - delegates to connection manager."""
        return FlightControllerConnection.get_serial_ports()  # type: ignore[no-any-return]

    def get_network_ports(self) -> list[str]:
        """Get all available network ports - delegates to connection manager."""
        return self._connection_manager.get_network_ports()

    def get_connection_tuples(self) -> list[tuple[str, str]]:
        """Get all available connections - delegates to connection manager."""
        return self._connection_manager.get_connection_tuples()

    # Parameters interface - Delegated to params manager

    def download_params(
        self,
        progress_callback: Callable[[int, int], None] | None = None,
        parameter_values_filename: Path | None = None,
        parameter_defaults_filename: Path | None = None,
        *,
        response_timeout: float | None = None,
        cancellation_requested: Callable[[], bool] | None = None,
    ) -> tuple[dict[str, float], ParDict]:
        """Download all parameters from flight controller - delegates to params manager."""
        params, defaults = self._params_manager.download_params(
            progress_callback,
            parameter_values_filename,
            parameter_defaults_filename,
            response_timeout=response_timeout,
            cancellation_requested=cancellation_requested,
        )
        # params_manager updates its fc_parameters internally, which we access via property
        return params, defaults

    def set_param(self, param_name: str, param_value: float) -> tuple[bool, str]:
        """Send a parameter write and handle any change to the autopilot's address."""
        master = self.master
        if param_name not in ("MAV_SYSID", "SYSID_THISMAV") or master is None:
            return self._params_manager.set_param(param_name, param_value)
        return self._set_system_id(master, param_name, param_value)

    def _set_system_id(self, master: MavlinkConnection, param_name: str, param_value: float) -> tuple[bool, str]:
        """Verify the new address before using it, or track it for reboot on older firmware."""
        if not isinstance(param_value, (int, float)) or not 1 <= param_value <= 255 or param_value != int(param_value):
            return False, _("The MAVLink system ID must be an integer from 1 to 255.")
        target = autopilot_request_target(self.info, master)
        new_target = int(param_value), target[1]
        if address_error := self._system_id_change_error(master, target, new_target):
            return False, address_error
        uid = self.info.hw_unique_id
        success, error = self._params_manager.set_param(param_name, param_value)
        if success:
            for listener in tuple(self._requested_address_listeners):
                listener(uid, target, new_target)
        if not success or self.master is not master:
            return False, error or _("The flight controller connection changed during the operation.")
        if new_target != target and self.info.applies_system_id_immediately(param_name):
            try:
                confirmed = self._connection_manager.confirm_autopilot_address(new_target)
            except (OSError, SerialException):
                confirmed = False
            if not confirmed:
                if self.master is master:
                    self.disconnect()
                return False, _("Could not verify the flight controller at its new MAVLink system ID. Reconnect to continue.")
            self._pending_system_id = None
            self._notify_autopilot_address_change(self.info.hw_unique_id, target, new_target)
        elif new_target != target or self._pending_system_id is not None:
            # Older firmware keeps responding at the old address until reboot.
            # PARAM_SET returning successfully only confirms that the packet was sent.
            try:
                stored_id = self.fetch_param(param_name)
            except (TimeoutError, OSError, SerialException):
                stored_id = None
            if self.master is not master or stored_id != param_value:
                return False, _("Could not verify the stored MAVLink system ID.")
            self._pending_system_id = _PendingAutopilotAddress(master, target, new_target)
        return True, ""

    def _system_id_change_error(
        self, master: MavlinkConnection, current_target: tuple[int, int], new_target: tuple[int, int]
    ) -> str:
        """Check that the original board is identifiable and the proposed address is available."""
        if new_target != current_target:
            if not self.info.hw_unique_id:
                return _("Cannot change the MAVLink system ID without a known flight controller hardware ID.")
            try:
                address_in_use = self._connection_manager.autopilot_address_in_use(new_target)
            except (OSError, SerialException):
                return _("Could not check whether the new MAVLink system ID is in use.")
            if address_in_use:
                return _("MAVLink system ID %(system_id)s is already in use.") % {"system_id": new_target[0]}
        if self.master is not master:
            return _("The flight controller connection changed during the operation.")
        return ""

    def fetch_param(self, param_name: str, timeout: int = 5) -> float | None:
        """Fetch a parameter from the flight controller - delegates to params manager."""
        return self._params_manager.fetch_param(param_name, timeout)

    def get_nonexistent_parameters(
        self, param_names: list[str], timeout: float = 2.0, *, cancellation_requested: Callable[[], bool] | None = None
    ) -> set[str]:
        """Return parameters explicitly reported absent by the flight controller."""
        return self._params_manager.get_nonexistent_parameters(
            param_names, timeout, cancellation_requested=cancellation_requested
        )

    def reset_all_parameters_to_default(self, *, target: tuple[int, int] | None = None) -> tuple[bool, str]:
        """Reset parameters and expect ArduPilot's default system ID after reboot."""
        master = self.master
        if master is None:
            return self._commands_manager.reset_all_parameters_to_default()
        if target is None:
            target = autopilot_request_target(self.info, master)
        default_system_id = self._params_manager.default_system_id
        if default_system_id is None:
            default_system_id = 2 if self.info.vehicle_type == "AntennaTracker" else 1
        default_target = default_system_id, target[1]
        if address_error := self._system_id_change_error(master, target, default_target):
            return False, address_error
        success, error = self._commands_manager.reset_all_parameters_to_default(target=target)
        if success and self.master is not master:
            return False, _("The flight controller connection changed during the operation.")
        if success:
            self._pending_system_id = _PendingAutopilotAddress(master, target, default_target, factory_reset=True)
        return success, error

    def reset_all_parameters_to_default_and_reconnect(
        self,
        progress_callback: Callable[[int, int], None] | None = None,
        extra_sleep_time: int | None = None,
    ) -> tuple[bool, str]:
        """Reset all parameters to defaults, then reboot and reconnect the flight controller."""
        master = self.master
        if master is None:
            return self.reset_all_parameters_to_default()
        target = autopilot_request_target(self.info, master)
        success, error_message = self.reset_all_parameters_to_default(target=target)
        if not success:
            return False, error_message

        reconnect_error = self.reset_and_reconnect(
            progress_callback,
            extra_sleep_time,
            target=target,
        )
        return (False, reconnect_error) if reconnect_error else (True, "")

    # Motor Test Functionality - Delegated to commands manager

    def test_motor(
        self, test_sequence_nr: int, motor_letters: str, motor_output_nr: int, throttle_percent: int, timeout_seconds: int
    ) -> tuple[bool, str]:
        """Test a specific motor - delegates to commands manager."""
        return self._commands_manager.test_motor(
            test_sequence_nr, motor_letters, motor_output_nr, throttle_percent, timeout_seconds
        )

    def test_all_motors(self, nr_of_motors: int, throttle_percent: int, timeout_seconds: int) -> tuple[bool, str]:
        """Test all motors simultaneously - delegates to commands manager."""
        return self._commands_manager.test_all_motors(nr_of_motors, throttle_percent, timeout_seconds)

    def test_motors_in_sequence(
        self, start_motor: int, motor_count: int, throttle_percent: int, timeout_seconds: int
    ) -> tuple[bool, str]:
        """Test motors in sequence - delegates to commands manager."""
        return self._commands_manager.test_motors_in_sequence(start_motor, motor_count, throttle_percent, timeout_seconds)

    def stop_all_motors(self) -> tuple[bool, str]:
        """Emergency stop for all motors - delegates to commands manager."""
        return self._commands_manager.stop_all_motors()

    def set_flight_mode(self, custom_mode: int) -> tuple[bool, str]:
        """Request a vehicle-specific flight mode - delegates to commands manager."""
        return self._commands_manager.set_flight_mode(custom_mode)

    def request_servo_output_messages(self, interval_microseconds: int = 200_000) -> tuple[bool, str]:
        """Request SERVO_OUTPUT_RAW telemetry - delegates to commands manager."""
        return self._commands_manager.request_servo_output_messages(interval_microseconds)

    # Accelerometer Calibration - Delegated to commands manager

    def start_accel_calibration_simple(self) -> tuple[bool, str]:
        """Run simple one-shot accelerometer calibration - delegates to commands manager."""
        return self._commands_manager.start_accel_calibration_simple()

    def start_accel_calibration_level(self) -> tuple[bool, str]:
        """Start level-trim calibration (sets AHRS_TRIM_*) without waiting for its ACK."""
        return self._commands_manager.start_accel_calibration_level()

    def poll_accel_calibration_level(self) -> tuple[bool, str] | None:
        """Poll level-trim calibration; return None while the FC is still working."""
        return self._commands_manager.poll_accel_calibration_level()

    def abort_accel_calibration_level(self) -> None:
        """Release a level calibration exchange abandoned by the active view."""
        self._commands_manager.abort_level_calibration()

    def send_accel_calibration_full_start(self) -> tuple[bool, str]:
        """Send the start command for interactive 6-position calibration - delegates to commands manager."""
        return self._commands_manager.send_accel_calibration_full_start()

    def poll_accel_cal_vehicle_pos(self) -> int | None:
        """Poll for a position-request from the FC during full accel calibration - delegates to commands manager."""
        return self._commands_manager.poll_accel_cal_vehicle_pos()

    def confirm_accel_vehicle_pos(self, position: int) -> tuple[bool, str]:
        """Confirm calibration position to the FC - delegates to commands manager."""
        return self._commands_manager.confirm_accel_vehicle_pos(position)

    def poll_scaled_imu(self) -> tuple[float, float, float] | None:
        """Read the latest SCALED_IMU reading - delegates to commands manager."""
        return self._commands_manager.poll_scaled_imu()

    def request_scaled_imu_messages(self, interval_microseconds: int = 200_000) -> tuple[bool, str]:
        """Request periodic SCALED_IMU messages - delegates to commands manager."""
        return self._commands_manager.request_scaled_imu_messages(interval_microseconds)

    def request_rc_receiver_messages(self, interval_microseconds: int = 200_000) -> tuple[bool, str]:
        """Request receiver telemetry intervals - delegates to commands manager."""
        return self._commands_manager.request_rc_receiver_messages(interval_microseconds)

    def get_message_interval(self, message_id: int) -> int | None:
        """Query the current interval of a MAVLink message."""
        return self._commands_manager.get_message_interval(message_id)

    def set_message_interval(self, message_id: int, interval_microseconds: int) -> tuple[bool, str, bool]:
        """Set the interval of one MAVLink message and indicate whether the controller rejected it."""
        return self._commands_manager.set_message_interval(message_id, interval_microseconds)

    def request_periodic_battery_status(self, interval_microseconds: int = 1000000) -> tuple[bool, str]:
        """Request periodic BATTERY_STATUS messages - delegates to commands manager."""
        return self._commands_manager.request_periodic_battery_status(interval_microseconds)

    def get_battery_statuses(self) -> tuple[dict[int, tuple[float, float]] | None, str]:
        """Get recent battery voltage and current readings, keyed by MAVLink battery ID."""
        return self._commands_manager.get_battery_statuses()

    def get_voltage_thresholds(self) -> tuple[float, float]:
        """Get battery voltage thresholds - delegates to commands manager."""
        return self._commands_manager.get_voltage_thresholds()

    def is_battery_monitoring_enabled(self) -> bool:
        """Check if battery monitoring is enabled - delegates to commands manager."""
        return self._commands_manager.is_battery_monitoring_enabled()

    def get_frame_info(self) -> tuple[int, int]:
        """Get frame class and frame type - delegates to commands manager."""
        return self._commands_manager.get_frame_info()

    # File operations - Delegated to files manager

    def upload_file(
        self, local_filename: str, remote_filename: str, progress_callback: Callable[[int, int], None] | None = None
    ) -> bool:
        """Upload a file to the flight controller - delegates to files manager."""
        return self._files_manager.upload_file(local_filename, remote_filename, progress_callback)

    def download_last_flight_log(
        self, local_filename: str, progress_callback: Callable[[int, int], None] | None = None
    ) -> LastLogDownloadResult:
        """Download the last log and retain the reason for failure."""
        return self._files_manager.download_last_flight_log(local_filename, progress_callback)

    def list_remote_files(
        self,
        remote_directory: str = "/APM/LOGS/",
    ) -> list[FlightControllerLogFile] | None:
        """List files and directories in a remote directory - delegates to files manager."""
        return self._files_manager.list_remote_files(remote_directory)

    def download_remote_file(
        self,
        remote_path: str,
        local_filename: str,
        progress_callback: Callable[[int, int], None] | None = None,
    ) -> bool:
        """Download one remote file - delegates to files manager."""
        return self._files_manager.download_remote_file(remote_path, local_filename, progress_callback)

    def verify_remote_file(self, remote_path: str, local_filename: str) -> bool | None:
        """Compare a transferred local file with the remote file CRC."""
        return self._files_manager.verify_remote_file(remote_path, local_filename)

    def check_file_upload(self, remote_path: str, local_filename: str) -> FileUploadCheckStatus:
        """Return an explicit outcome for remote upload preflight."""
        return self._files_manager.check_file_upload(remote_path, local_filename)

    def upload_file_if_needed(
        self,
        local_filename: str,
        remote_filename: str,
        progress_callback: Callable[[int, int], None] | None = None,
    ) -> FileUploadResult:
        """Recheck remote state and upload through the files manager."""
        return self._files_manager.upload_file_if_needed(local_filename, remote_filename, progress_callback)

    def make_remote_directory(self, remote_directory: str) -> bool:
        """Create a remote directory - delegates to files manager."""
        return self._files_manager.make_remote_directory(remote_directory)

    def delete_remote_path(self, remote_path: str, is_directory: bool = False) -> bool:
        """Delete a remote file or directory - delegates to files manager."""
        return self._files_manager.delete_remote_path(remote_path, is_directory)

    def rename_remote_path(self, remote_path: str, new_remote_path: str) -> bool:
        """Rename a remote file or directory - delegates to files manager."""
        return self._files_manager.rename_remote_path(remote_path, new_remote_path)

    # Static methods and properties

    @staticmethod
    def add_argparse_arguments(parser: ArgumentParser) -> ArgumentParser:
        parser.add_argument(
            "--baudrate",
            type=int,
            default=DEFAULT_BAUDRATE,
            help=_("MAVLink serial connection baudrate to the flight controller. Default is %(default)s"),
        )
        parser.add_argument(  # type: ignore[attr-defined]
            "--device",
            type=str,
            default="",
            help=_(
                "MAVLink connection string to the flight controller. "
                'If set to "none" no connection is made. '
                'If set to "file" the file params.param is used. '
                "Default is autodetection"
            ),
        ).completer = lambda **_: FlightController.get_serial_ports()  # pyright: ignore[reportAttributeAccessIssue]
        parser.add_argument(
            "-r",
            "--reboot-time",
            type=int,
            min=5,
            max=50,
            action=CheckRange,
            default=DEFAULT_REBOOT_TIME,
            help=_("Flight controller reboot time. Default is %(default)s"),
        )
        return parser

    # Compass Calibration

    def start_compass_calibration(self) -> tuple[bool, str]:
        """Start onboard compass calibration."""
        return self._commands_manager.start_compass_calibration()

    def cancel_compass_calibration(self) -> tuple[bool, str]:
        """Cancel ongoing compass calibration."""
        return self._commands_manager.cancel_compass_calibration()

    def get_compass_calibration_progress(self) -> list[CompassCalibrationUpdate]:
        """Get compass calibration progress."""
        return self._commands_manager.get_compass_calibration_progress()
