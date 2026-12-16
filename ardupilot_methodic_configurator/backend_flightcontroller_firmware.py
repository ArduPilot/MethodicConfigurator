"""
Coordinate one firmware upload attempt and its effect on the controller connection.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2024-2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

from dataclasses import dataclass
from enum import Enum, auto
from logging import debug as logging_debug
from logging import warning as logging_warning
from typing import TYPE_CHECKING

from ardupilot_methodic_configurator import _
from ardupilot_methodic_configurator.backend_flightcontroller_bootloader import (
    FlightControllerBootloaderBackend,
    open_serial_transport,
    report_progress_safely,
)
from ardupilot_methodic_configurator.backend_flightcontroller_firmware_usb import FirmwareUsbTarget
from ardupilot_methodic_configurator.data_model_firmware_upload import (
    FirmwareBootloaderEntryUnconfirmedError,
    FirmwareBootloaderRecoveryError,
    FirmwareConfirmationError,
    FirmwareConnectionError,
    FirmwareIdentityError,
    FirmwareReconnectError,
    FirmwareUploadCancelledError,
    UploadStage,
    parse_apj_board_id,
    verify_expected_firmware_digest,
    verify_reconnected_firmware,
)

if TYPE_CHECKING:
    from collections.abc import Callable
    from pathlib import Path

    from ardupilot_methodic_configurator.backend_flightcontroller_bootloader import (
        CancellationRequested,
        ConfirmationRequested,
        ProgressCallback,
        SerialFactory,
    )
    from ardupilot_methodic_configurator.backend_flightcontroller_firmware_usb import SerialDeviceIdentity
    from ardupilot_methodic_configurator.backend_flightcontroller_protocols import (
        FlightControllerCommandsProtocol,
        FlightControllerConnectionProtocol,
        FlightControllerParamsProtocol,
    )
    from ardupilot_methodic_configurator.data_model_firmware_upload import BootloaderInfo, FirmwareImage

FIRMWARE_RECONNECT_RESOLVE_TIMEOUT = 15.0


@dataclass(frozen=True)
class FirmwareUploadOptions:  # pylint: disable=too-many-instance-attributes
    """Settings and notifications supplied with one APJ upload."""

    baudrate: int
    timeout: float
    full_erase: bool
    expected_sha256: str | None
    serial_factory: "SerialFactory | None"
    cancellation_requested: "CancellationRequested | None"
    confirmation_requested: "ConfirmationRequested | None"
    progress_callback: "ProgressCallback | None"


class _LinkState(Enum):
    MAVLINK = auto()
    BOOTLOADER_ONLY = auto()
    ENTERED_BOOTLOADER = auto()
    REBOOTED_AFTER_ENTRY = auto()
    REBOOTED_BOOTLOADER_ONLY = auto()


class FirmwareUploadAttempt:  # pylint: disable=too-few-public-methods,too-many-instance-attributes
    """Own entry, verified application reconnect, and safe recovery for one upload."""

    def __init__(  # pylint: disable=too-many-arguments
        self,
        connection: "FlightControllerConnectionProtocol",
        parameters: "FlightControllerParamsProtocol",
        commands: "FlightControllerCommandsProtocol",
        *,
        disconnect: "Callable[[], None]",
        remember_connection: "Callable[[], None]",
        clock: "Callable[[], float]",
        sleep: "Callable[[float], None]",
    ) -> None:
        self._connection = connection
        self._parameters = parameters
        self._commands = commands
        self._disconnect = disconnect
        self._remember_connection = remember_connection
        self._clock = clock
        self._sleep = sleep
        self._link_state = _LinkState.BOOTLOADER_ONLY if connection.bootloader_only else _LinkState.MAVLINK

    def upload(
        self, path: "Path", options: FirmwareUploadOptions, *, expected_bootloader_identity: "SerialDeviceIdentity | None"
    ) -> "BootloaderInfo":
        """Flash the trusted APJ and reconnect, or recover only after a safe reboot."""
        if options.confirmation_requested is None:
            msg = _("firmware upload requires explicit confirmation before entering the bootloader")
            raise FirmwareConfirmationError(msg)
        target = self._capture_target(expected_bootloader_identity)
        backend = FlightControllerBootloaderBackend(
            target.device,
            options.baudrate,
            timeout=options.timeout,
            enter_bootloader=None if self._link_state is _LinkState.BOOTLOADER_ONLY else self._enter_bootloader,
            serial_factory=options.serial_factory if options.serial_factory is not None else open_serial_transport,
            device_resolver=target.resolve_bootloader_port,
            verify_device_after_open=self._link_state is _LinkState.BOOTLOADER_ONLY,
            on_safe_reboot=self._record_safe_reboot,
            sleep=self._sleep,
        )
        image = backend.inspect_firmware(path)
        if options.expected_sha256 is None:
            msg = _("firmware upload requires a trusted SHA-256 for the selected APJ payload")
            raise FirmwareConfirmationError(msg)
        verify_expected_firmware_digest(image, options.expected_sha256)
        if not target.has_stable_identity:
            msg = _("firmware upload requires a stable USB serial number or USB location")
            raise FirmwareConnectionError(msg)

        previous_parameters = self._parameters.fc_parameters.copy()
        report_progress_safely(options.progress_callback, UploadStage.ENTERING_BOOTLOADER, 0, 1)
        try:
            info = backend.upload(
                image,
                full_erase=options.full_erase,
                cancellation_requested=options.cancellation_requested,
                confirmation_requested=options.confirmation_requested,
                progress_callback=options.progress_callback,
                connected_board_id=target.board_id,
            )
        except Exception as exc:
            self._recover(target, exc, previous_parameters)
            raise
        self._finish(target, image, options.progress_callback)
        return info

    def _capture_target(self, expected_bootloader_identity: "SerialDeviceIdentity | None") -> FirmwareUsbTarget:
        board_id = parse_apj_board_id(self._connection.info.apj_board_id)
        if board_id is None:
            msg = _("firmware upload requires the connected flight controller APJ board_id")
            raise FirmwareConnectionError(msg)
        bootloader_only = self._link_state is _LinkState.BOOTLOADER_ONLY
        connected_identity = self._connection.bootloader_device_identity
        if expected_bootloader_identity is not None and (
            not bootloader_only or connected_identity != expected_bootloader_identity
        ):
            msg = _("The detected bootloader connection changed. Reconnect the flight controller before uploading firmware.")
            raise FirmwareConnectionError(msg)
        return FirmwareUsbTarget.capture(
            self._connection.comport_device,
            board_id,
            bootloader_only=bootloader_only,
            connected_identity=connected_identity,
        )

    def _enter_bootloader(self) -> None:
        if self._connection.master is None:
            msg = _("flight-controller connection was lost before bootloader entry")
            raise FirmwareConnectionError(msg)
        try:
            accepted, error_message = self._commands.reboot_to_bootloader()
        except FirmwareBootloaderEntryUnconfirmedError as exc:
            # USB identity and board validation still gate discovery and erase.
            logging_debug("%s; checking the controller's bootloader", exc)
        else:
            if not accepted:
                msg = _("flight controller rejected bootloader entry: {error}").format(error=error_message)
                raise FirmwareConnectionError(msg)
        self._link_state = _LinkState.ENTERED_BOOTLOADER
        self._sleep(0.3)  # Let the MAVLink command leave before releasing the port.
        self._disconnect()

    def _record_safe_reboot(self) -> None:
        if self._link_state is _LinkState.BOOTLOADER_ONLY:
            self._link_state = _LinkState.REBOOTED_BOOTLOADER_ONLY
        elif self._link_state is _LinkState.ENTERED_BOOTLOADER:
            self._link_state = _LinkState.REBOOTED_AFTER_ENTRY

    def _reconnect(self, target: FirmwareUsbTarget) -> str:
        deadline = self._clock() + FIRMWARE_RECONNECT_RESOLVE_TIMEOUT
        last_error = ""
        while self._clock() < deadline:
            try:
                device = target.resolve_application_port()
            except OSError as exc:
                last_error = str(exc)
            else:
                baudrate = getattr(self._connection, "active_baudrate", self._connection.baudrate)
                last_error = self._connection.connect(device, log_errors=False, baudrate=baudrate)
                if not last_error:
                    return ""
            self._sleep(0.1)
        return _("cannot resolve the flight-controller serial device: {error}").format(error=last_error)

    def _finish(self, target: FirmwareUsbTarget, image: "FirmwareImage", progress: "ProgressCallback | None") -> None:
        # A flashed image invalidates cached parameters even if reconnect fails.
        if self._connection.bootloader_only:
            self._disconnect()
        else:
            self._parameters.clear_parameters()
        report_progress_safely(progress, UploadStage.RECONNECTING, 0, 1)
        failure = self._reconnect_verified(target, image)
        if isinstance(failure, FirmwareIdentityError):
            raise failure
        if failure:
            msg = _(
                "firmware was written and verified, but the flight controller could not be reconnected automatically: "
                "{error}. Reconnect it manually before continuing."
            ).format(error=failure)
            raise FirmwareReconnectError(msg)
        report_progress_safely(progress, UploadStage.RECONNECTING, 1, 1)

    def _recover(self, target: FirmwareUsbTarget, error: Exception, previous_parameters: dict[str, float]) -> None:
        if self._link_state is _LinkState.REBOOTED_BOOTLOADER_ONLY:
            # The recovery reboot ended the bootloader-only connection, so the user must Connect again.
            self._disconnect()
            return
        if self._link_state is not _LinkState.REBOOTED_AFTER_ENTRY or isinstance(error, FirmwareBootloaderRecoveryError):
            return
        cancelled = isinstance(error, FirmwareUploadCancelledError)
        failure = self._reconnect_verified(target)
        if isinstance(failure, FirmwareIdentityError):
            if cancelled:
                raise failure from error
        elif failure:
            logging_warning(_("Unable to reconnect after safe firmware-upload abort: %s"), failure)
            if cancelled:
                msg = _("Firmware upload was cancelled, but reconnection failed: {error}. Restart AMC to reconnect.").format(
                    error=failure
                )
                raise FirmwareConnectionError(msg) from error
        elif cancelled:
            self._parameters.fc_parameters.update(previous_parameters)

    def _reconnect_verified(
        self, target: FirmwareUsbTarget, image: "FirmwareImage | None" = None
    ) -> str | FirmwareIdentityError | None:
        """Remember the port only after USB resolution and MAVLink board verification succeed."""
        reconnect_error = self._reconnect(target)
        if reconnect_error:
            return reconnect_error
        board_id = self._connection.info.apj_board_id
        try:
            if image is not None:
                verify_reconnected_firmware(image, board_id=board_id)
            elif board_id != str(target.board_id):
                msg = _("The reconnected board does not match the controller before cancellation. Restart AMC.")
                raise FirmwareIdentityError(msg)
        except FirmwareIdentityError as exc:
            self._disconnect()
            return exc
        self._remember_connection()
        return None
