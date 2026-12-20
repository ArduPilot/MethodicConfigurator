"""
Flight controller connection management.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2024-2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

import contextlib
from collections import deque
from collections.abc import Callable, Sequence
from datetime import datetime
from logging import debug as logging_debug
from logging import error as logging_error
from logging import info as logging_info
from logging import warning as logging_warning
from operator import is_not
from os import name as os_name
from os import path as os_path
from os import readlink as os_readlink
from sys import platform as sys_platform
from time import monotonic
from time import sleep as time_sleep
from time import time as time_time
from typing import TYPE_CHECKING, Any, ClassVar, Optional, Union, cast, no_type_check

import serial.tools.list_ports
import serial.tools.list_ports_common
from pymavlink import mavutil
from pymavlink.dialects.v20.ardupilotmega import MAVLink_autopilot_version_message
from serial.serialutil import SerialException
from serial.tools.list_ports_common import ListPortInfo

from ardupilot_methodic_configurator import _
from ardupilot_methodic_configurator.backend_flightcontroller_bootloader import (
    BootloaderClient,
    capture_serial_device_identity,
    open_serial_transport,
)
from ardupilot_methodic_configurator.backend_flightcontroller_factory_mavlink import (
    MavlinkConnectionFactory,
    SystemMavlinkConnectionFactory,
)
from ardupilot_methodic_configurator.backend_flightcontroller_factory_serial import (
    SerialPortDiscovery,
    SystemSerialPortDiscovery,
)
from ardupilot_methodic_configurator.backend_radio_status import RadioStatusBackend
from ardupilot_methodic_configurator.data_model_fc_diagnostics import StatusTextAssembler, message_source
from ardupilot_methodic_configurator.data_model_fc_ids import APJ_BOARD_ID_NAME_DICT, VID_PID_PRODUCT_DICT, VID_VENDOR_DICT
from ardupilot_methodic_configurator.data_model_firmware_upload import FirmwareUploadError
from ardupilot_methodic_configurator.data_model_flightcontroller_info import FlightControllerInfo, autopilot_request_target

if TYPE_CHECKING:
    from ardupilot_methodic_configurator.backend_flightcontroller_bootloader import SerialDeviceIdentity
    from ardupilot_methodic_configurator.backend_flightcontroller_protocols import MavlinkConnection

# pymavlink initializes this dialect module dynamically and types it as optional.
mavlink = cast("Any", mavutil.mavlink)

_KNOWN_FC_MANUFACTURERS = tuple(
    manufacturer.casefold() for manufacturers in VID_VENDOR_DICT.values() for manufacturer in manufacturers
)
_KNOWN_FC_BOARD_NAMES = tuple(board.casefold() for boards in VID_PID_PRODUCT_DICT.values() for board in boards)
_KNOWN_FC_USB_IDS = frozenset(VID_PID_PRODUCT_DICT)
_KNOWN_TELEMETRY_USB_SERIAL_IDS = frozenset(
    {
        (0x0403, 0x6001),  # FTDI FT232R USB-to-serial cable
        (0x10C4, 0xEA60),  # Silicon Labs CP2102
    }
)


def _connection_device_key(device: str, *, raise_on_resolution_error: bool = False) -> str:
    """
    Deduplicate connection aliases without resolving COM or network endpoints.

    Presence checks can request resolution errors instead of an uncertain fallback.
    """
    # Windows realpath can open COM devices and time out on Bluetooth ports.
    # COM28, com28 and \\.\COM28 identify the same endpoint without any I/O.
    com_device = device.removeprefix("\\\\.\\").upper()
    if com_device.startswith("COM") and com_device[3:].isdigit():
        return com_device
    if device.startswith(("udp", "tcp")):
        return device
    try:
        return os_path.realpath(device)
    except OSError:
        if raise_on_resolution_error:
            raise
        # Inaccessible or disappearing POSIX paths must remain usable fallbacks.
        return device


_NETWORK_ENDPOINT_PREFIXES = (
    "udp:",
    "udpin:",
    "udpout:",
    "udpbcast:",
    "mcast:",
    "tcp:",
    "tcpin:",
    "tcpout:",
    "uds:",
    "unix:",
    "ws:",
    "wss:",
    "wsserver:",
)


def is_network_endpoint(device: str) -> bool:
    """Return whether a connection string selects a MAVLink socket rather than a serial device."""
    if device.lower().startswith(_NETWORK_ENDPOINT_PREFIXES):
        return True
    # PyMAVLink accepts bare host:port strings for UDP. Serial paths may also contain colons.
    return ":" in device and "/" not in device and "\\" not in device


_FLIGHT_CONTROLLER_RANK = 3  # Minimum _serial_port_autodetect_rank for a known flight-controller USB ID or name


def _serial_port_autodetect_rank(port: ListPortInfo) -> int:
    """Rank USB metadata without opening the port; larger values are tried first."""
    usb_id = (port.vid, port.pid)
    if usb_id in _KNOWN_FC_USB_IDS:
        return 4

    metadata = " ".join(
        str(value).casefold()
        for value in (port.description, port.manufacturer, port.product, port.interface)
        if value and str(value).casefold() != "n/a"
    )
    if "mavlink" in metadata or any(name in metadata for name in _KNOWN_FC_MANUFACTURERS + _KNOWN_FC_BOARD_NAMES):
        return 3
    if usb_id in _KNOWN_TELEMETRY_USB_SERIAL_IDS:
        return 2
    return 0


# pylint: disable=too-many-lines


DEFAULT_BAUDRATE: int = 115200
FC_STATUS_TEXT_BUFFER_LIMIT = 100
DEVICE_FC_PARAM_FROM_FILE: str = "file"  # Special device name to simulate FC parameters from params.param file
# https://github.com/ArduPilot/ardupilot/blob/master/libraries/AP_SerialManager/AP_SerialManager.cpp#L741C1-L757C32
SUPPORTED_BAUDRATES: list[str] = [
    "1200",
    "2400",
    "4800",
    "9600",
    "19200",
    "38400",
    "57600",
    "100000",
    "111100",
    "115200",
    "230400",
    "256000",
    "460800",
    "500000",
    "921600",
    "1500000",
    "2000000",
]


class FlightControllerConnection:  # pylint: disable=too-many-instance-attributes
    """
    Manages flight controller connection establishment and lifecycle.

    This class handles all aspects of connecting to a flight controller:
    - Port discovery (serial and network)
    - Connection establishment with retries
    - Vehicle detection from heartbeats
    - Autopilot version and banner retrieval
    - Connection error handling and guidance
    """

    # Connection timeout constants
    CONNECTION_RETRY_COUNT: ClassVar[int] = 3
    CONNECTION_TIMEOUT: ClassVar[int] = 5
    CONNECTION_RETRY_TIMEOUT: ClassVar[int] = 2
    CONNECTION_RETRY_DELAY: ClassVar[float] = 1.0
    HEARTBEAT_POLL_DELAY: ClassVar[float] = 0.1
    BANNER_RECEIVE_TIMEOUT: ClassVar[float] = 1.0
    AUTOPILOT_ADDRESS_PROBE_TIMEOUT: ClassVar[float] = 1.0
    RECENT_SYSTEM_TRAFFIC_SECONDS: ClassVar[float] = 3.0
    # Bootloader-only probe: the bootloader's own serial rate and per-read timeout
    BOOTLOADER_PROBE_BAUDRATE: ClassVar[int] = 115200
    BOOTLOADER_PROBE_TIMEOUT: ClassVar[float] = 2.0

    # Default network ports to try
    DEFAULT_NETWORK_PORTS: ClassVar[list[str]] = [
        "tcp:127.0.0.1:5760",
        "udp:0.0.0.0:14550",
    ]

    def __init__(
        self,
        info: FlightControllerInfo,
        baudrate: int = DEFAULT_BAUDRATE,
        network_ports: list[str] | None = None,
        serial_port_discovery: SerialPortDiscovery | None = None,
        mavlink_connection_factory: MavlinkConnectionFactory | None = None,
    ) -> None:
        """
        Initialize the connection manager.

        Args:
            info: Flight controller information object to populate
            baudrate: Default baud rate for serial connections
            network_ports: Optional list of network ports to try (overrides defaults)
            serial_port_discovery: Optional serial port discovery service
            mavlink_connection_factory: Optional MAVLink connection factory service

        """
        self.info = info
        self.master: MavlinkConnection | None = None
        self.comport: mavutil.SerialPort | serial.tools.list_ports_common.ListPortInfo | None = None
        # True when only a bootloader answered: no MAVLink master, but its serial port can be flashed
        self.bootloader_only = False
        self.bootloader_device_identity: SerialDeviceIdentity | None = None
        # True when the last connection attempt opened the port but received no heartbeat
        self._heartbeat_missing = False
        self._baudrate = baudrate
        self._active_baudrate = baudrate
        self._network_ports = list(network_ports) if network_ports is not None else self.DEFAULT_NETWORK_PORTS[:]
        self._connection_tuples: list[tuple[str, str]] = []
        self._logged_connection_tuples: list[tuple[str, str]] | None = None  # None = never logged
        self._serial_port_discovery: SerialPortDiscovery = serial_port_discovery or SystemSerialPortDiscovery()
        self._mavlink_connection_factory: MavlinkConnectionFactory = (
            mavlink_connection_factory or SystemMavlinkConnectionFactory()
        )
        self._banner_text_buffer: list[str] = []
        self._status_text_buffer: deque[tuple[datetime, str]] = deque(maxlen=FC_STATUS_TEXT_BUFFER_LIMIT)
        self._status_text_assembler = StatusTextAssembler()
        self._receiving_banner = False
        self._radio_status = RadioStatusBackend()

    @property
    def banner_text_buffer(self) -> list[str]:
        """Return startup banner text from the flight controller."""
        return list(self._banner_text_buffer)

    @property
    def status_text_buffer(self) -> list[str]:
        """Return the latest runtime STATUSTEXT messages."""
        return [text for _received_at, text in self._status_text_buffer if text not in self._banner_text_buffer]

    @property
    def status_text_display_buffer(self) -> list[str]:
        """Return runtime STATUSTEXT lines newest first, prefixed with their local arrival time."""
        return [
            f"[{received_at:%Y-%m-%d %H:%M:%S}] {text}"
            for received_at, text in reversed(self._status_text_buffer)
            if text not in self._banner_text_buffer
        ]

    def append_status_text(self, text: str) -> None:
        """Retain a received STATUSTEXT message for the flight-controller banner window."""
        status_text = text.strip()
        if not status_text:
            return
        if self._receiving_banner:
            if status_text not in self._banner_text_buffer:
                self._banner_text_buffer.append(status_text)
            self._status_text_buffer = deque(
                ((received_at, text) for received_at, text in self._status_text_buffer if text != status_text),
                maxlen=FC_STATUS_TEXT_BUFFER_LIMIT,
            )
            return
        if status_text in self._banner_text_buffer:
            return
        self._status_text_buffer.append((datetime.now().astimezone(), status_text))

    def poll_status_text(self) -> list[str]:
        """Read a bounded batch while the diagnostics UI exclusively owns the idle connection."""
        deadline = monotonic() + 0.02
        try:
            for _packet in range(1000):
                if self.master is None or monotonic() >= deadline:
                    break
                if self.master.recv_match(blocking=False) is None:  # pyright: ignore[reportAttributeAccessIssue]
                    break
        except (OSError, SerialException) as exc:
            logging_debug("Failed to read flight-controller diagnostics: %s", exc)
        return self.status_text_buffer

    def _register_status_text_hook(self, master: object) -> None:
        """Register a PyMAVLink message hook to capture STATUSTEXT before type filtering."""
        message_hooks = getattr(master, "message_hooks", None)
        if isinstance(message_hooks, list) and self._capture_status_text not in message_hooks:
            message_hooks.append(self._capture_status_text)

    def _capture_status_text(self, master: object, message: object) -> None:
        """Capture STATUSTEXT messages whenever PyMAVLink parses an incoming packet."""
        get_message_type = getattr(message, "get_type", None)
        if not callable(get_message_type) or get_message_type() != "STATUSTEXT":
            return
        source = message_source(message)
        target_system, target_component = autopilot_request_target(self.info, master)
        if isinstance(target_system, int) and target_system > 0 and (source is None or source[0] != target_system):
            return
        if isinstance(target_component, int) and target_component > 0 and (source is None or source[1] != target_component):
            return
        status_text = self._status_text_assembler.assemble(message)
        if status_text is not None:
            self.append_status_text(status_text)

    def _clear_diagnostics(self) -> None:
        """Reset complete and unfinished diagnostics at connection boundaries."""
        self._banner_text_buffer.clear()
        self._status_text_buffer.clear()
        self._status_text_assembler.clear()
        self._receiving_banner = False

    def discover_connections(
        self,
        progress_callback: Callable[[int, int], None] | None = None,
        preserved_connections: Sequence[str] | None = None,
    ) -> None:
        """
        Discover all available connections (serial and network ports).

        Populates the list of available serial ports and network ports
        that can be used to connect to a flight controller.

        Args:
            progress_callback: Optional callback for progress updates. Signature: callback(current, total)
            preserved_connections: Optional sequence of connection strings (e.g. from persistent history)
                that should always appear in the available connections list even when not auto-discovered.
                The caller (frontend) is responsible for supplying these so the backend stays
                free of any dependency on the settings/filesystem layer.

        """
        if progress_callback:
            progress_callback(82, 100)

        comports = self._serial_port_discovery.get_available_ports()

        if progress_callback:
            progress_callback(90, 100)

        netports = self.get_network_ports()

        if progress_callback:
            progress_callback(95, 100)

        # list of tuples with the first element being the port name and the second element being the port description
        self._connection_tuples = [(port.device, port.description) for port in comports] + [(port, port) for port in netports]
        # Merge caller-supplied preserved connections (e.g. persistent history) that are not auto-discovered
        if preserved_connections:
            auto_discovered = {t[0] for t in self._connection_tuples}
            # Guard: str is itself a Sequence[str], so iterating it would yield individual characters.
            # Treat a bare string as a single preserved connection rather than a char sequence.
            preserved_iter = (preserved_connections,) if isinstance(preserved_connections, str) else preserved_connections
            for conn in preserved_iter:
                # Skip falsy/empty connection identifiers
                if not conn or conn == _("Add another"):
                    continue
                if conn not in auto_discovered:
                    self._connection_tuples.append((conn, conn))
                    # Track newly added preserved connections to avoid duplicates
                    auto_discovered.add(conn)
        self._log_connection_changes()
        # now that it is logged, add the 'Add another' tuple
        self._connection_tuples += [(_("Add another"), _("Add another"))]

    def _log_connection_changes(self) -> None:
        """Log port list on first discovery; log only added/removed ports on subsequent discoveries."""
        current = self._connection_tuples
        previous = self._logged_connection_tuples

        if previous is None:
            # First discovery - log everything
            logging_info(_("Available connection ports are:"))
            for port in current:
                logging_info("%s - %s", port[0], port[1])
        else:
            current_set = set(current)
            previous_set = set(previous)
            for port in sorted(current_set - previous_set):
                logging_info(_("Connection port added: %s - %s"), port[0], port[1])
            for port in sorted(previous_set - current_set):
                logging_info(_("Connection port removed: %s - %s"), port[0], port[1])

        self._logged_connection_tuples = list(current)

    def start_gcs_heartbeat(self) -> None:
        """Keep GCS heartbeats alive until disconnect once a telemetry host requests them."""
        if self.master is not None:
            self._radio_status.start(self.master)

    def disconnect(self) -> None:
        """Close the connection to the flight controller."""
        self._radio_status.close()
        if self.master is not None:
            with contextlib.suppress(Exception):
                self.master.close()  # pyright: ignore[reportAttributeAccessIssue]
            self.master = None
        self.bootloader_only = False
        self.bootloader_device_identity = None
        self._clear_diagnostics()
        self.info.reset()

    def add_connection(self, connection_string: str) -> bool:
        """
        Add a connection string to the list of available connections.

        Args:
            connection_string: Connection string (e.g., "COM3", "tcp:localhost:5760")

        Returns:
            bool: True if connection string is valid and added

        """
        if connection_string:
            # Check if connection_string is not the first element of any tuple in self._connection_tuples
            if all(connection_string != t[0] for t in self._connection_tuples):
                self._connection_tuples.insert(-1, (connection_string, connection_string))
                logging_debug(_("Added connection %s"), connection_string)
                return True
            logging_debug(_("Did not add duplicated connection %s"), connection_string)
        else:
            logging_debug(_("Did not add empty connection"))
        return False

    def _register_and_try_connect(
        self,
        comport: mavutil.SerialPort | serial.tools.list_ports_common.ListPortInfo,
        progress_callback: Callable[[int, int], None] | None,
        baudrate: int,
        log_errors: bool,
        retries: int = 3,
    ) -> str:
        """
        Register a device in the connection list (if missing) and attempt connection.

        Args:
            comport: Serial port object to register and connect to
            progress_callback: Optional callback for progress updates
            baudrate: Baud rate for serial connections
            log_errors: Whether to log errors
            retries: Number of connection attempts (default: 3)

        Returns:
            str: empty string on success, or error message.

        """
        # set comport for subsequent calls
        self.comport = comport
        # Add the detected port to the list of available connections if it is not there
        if self.comport and self.comport.device not in [t[0] for t in self._connection_tuples]:
            self._connection_tuples.insert(-1, (self.comport.device, getattr(self.comport, "description", "")))
        # Try to connect
        return self.create_connection_with_retry(
            progress_callback=progress_callback,
            baudrate=baudrate,
            log_errors=log_errors,
            timeout=self.CONNECTION_RETRY_TIMEOUT,
            retries=retries,
        )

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
    ) -> str:
        """
        Establishes a connection to the FlightController using a specified device.

        This method attempts to connect to the FlightController using the provided device
        connection string. If no device is specified, it ranks candidates using USB IDs
        and serial-port metadata, then opens them in priority order to confirm MAVLink.
        If no candidate connects, it tries the "standard" ArduPilot UDP and TCP connections.

        Args:
            device (str): The connection string to the flight controller. If an empty string
                        is provided, the method attempts to auto-detect a serial port.
            progress_callback (callable, optional): A callback function to report the progress
                                                    of the connection attempt. Default is None.
            log_errors: log errors
            baudrate (int, optional): The baudrate to use for the connection. If None,
                                    uses the default baudrate from initialization.
            timeout: Heartbeat collection window for an explicit device. Autodetection
                     uses CONNECTION_RETRY_TIMEOUT for its probes.
            allow_bootloader: Only for firmware upload. When no MAVLink heartbeat is received,
                     accept a serial port whose only answer is the bootloader. Such a connection
                     has no MAVLink master and can only be used to flash firmware.
            expected_target: Restrict heartbeat selection on the specified device.
            expected_uid: Require the original controller's hardware identity.

        Returns:
            str: An error message if the connection fails, otherwise an empty string indicating
                a successful connection.

        """
        connection_baudrate = baudrate if baudrate is not None else self._baudrate
        self._active_baudrate = connection_baudrate

        # Always clear cached metadata before attempting a new connection so UI
        # components never display stale data while we probe ports.
        self._clear_diagnostics()
        self.info.reset()
        self.bootloader_only = False
        self.bootloader_device_identity = None

        if device:
            if device == "none":
                return ""
            return self._connect_explicit_device(
                device,
                progress_callback,
                connection_baudrate,
                log_errors,
                timeout,
                allow_bootloader,
                expected_target=expected_target,
                expected_uid=expected_uid,
            )

        if progress_callback:
            progress_callback(10, 100)  # Starting serial detection
        autodetect_serial = self._auto_detect_serial() or []
        if self._connect_autodetected_serial(autodetect_serial, progress_callback, connection_baudrate):
            return ""
        # Only firmware upload accepts a port answering just the bootloader, and only after every MAVLink probe failed
        if allow_bootloader and any(
            self._try_bootloader_connection(comport) for comport in self._bootloader_probe_candidates(autodetect_serial)
        ):
            return ""
        if self._connect_network_ports(progress_callback):
            return ""
        return _("No auto-detected ports responded.")

    def _connect_explicit_device(  # pylint: disable=too-many-arguments,too-many-positional-arguments
        self,
        device: str,
        progress_callback: Callable[[int, int], None] | None,
        baudrate: int,
        log_errors: bool,
        timeout: int,
        allow_bootloader: bool,
        *,
        expected_target: tuple[int, int] | None,
        expected_uid: str,
    ) -> str:
        """Connect to a user-selected device; return an error message, or an empty string on success."""
        self.add_connection(device)
        self.comport = mavutil.SerialPort(device=device, description=device)
        err = self.create_connection_with_retry(
            progress_callback=progress_callback,
            baudrate=baudrate,
            log_errors=log_errors,
            timeout=timeout,
            expected_target=expected_target,
            expected_uid=expected_uid,
        )
        # Only a silent port can be a bootloader; a port that answered MAVLink or failed to open cannot
        if (
            err
            and allow_bootloader
            and self._heartbeat_missing
            and not is_network_endpoint(device)
            and self._try_bootloader_connection(self.comport)
        ):
            return ""
        return err

    def _connect_autodetected_serial(
        self,
        comports: list[mavutil.SerialPort],
        progress_callback: Callable[[int, int], None] | None,
        baudrate: int,
    ) -> bool:
        """Try each autodetected serial endpoint for MAVLink; return True on the first success."""
        # Prefer the last endpoint, as dual-interface FCs commonly expose SLCAN
        # first and MAVLink second. Fall back to the other detected endpoints.
        for index, comport in enumerate(reversed(comports)):
            self._resolve_posix_soft_link(comport)
            if progress_callback:
                progress_callback(25 + index * 20 // max(1, len(comports)), 100)
            if (
                self._register_and_try_connect(
                    comport=comport, progress_callback=progress_callback, baudrate=baudrate, log_errors=False
                )
                == ""
            ):
                return True
        return False

    @staticmethod
    def _resolve_posix_soft_link(comport: mavutil.SerialPort) -> None:
        """Resolve each Linux symlink separately; only one endpoint may carry MAVLink."""
        if os_name != "posix":
            return
        try:
            device = comport.device
            logging_debug(_("Auto-detected device %s"), device)
            softlink_dir = os_path.dirname(device)
            comport.device = os_path.abspath(os_path.join(softlink_dir, os_readlink(device)))
            logging_debug(_("Resolved soft link %s to %s"), device, comport.device)
        except OSError:
            pass  # Not a soft link, proceed with the original device path

    def _connect_network_ports(self, progress_callback: Callable[[int, int], None] | None) -> bool:
        """Try the "standard" ArduPilot UDP and TCP endpoints; return True on the first success."""
        if progress_callback:
            progress_callback(50, 100)  # Starting network detection
        netports = self.get_network_ports()
        for i, port in enumerate(netports):
            logging_debug(_("Trying network port %s"), port)
            err = self._register_and_try_connect(
                comport=mavutil.SerialPort(device=port, description=port),
                progress_callback=progress_callback,
                baudrate=self._baudrate,
                log_errors=False,
                retries=2,
            )
            if progress_callback:
                # Calculate progress: 50-100% range, update before attempting connection
                progress_callback(50 + int(i * 50 / len(netports)), 100)
            if err == "":
                return True
        return False

    def _bootloader_probe_candidates(self, comports: list[mavutil.SerialPort]) -> list[mavutil.SerialPort]:
        """Keep only ports whose USB metadata identifies a flight controller, so unrelated devices are never probed."""
        ranks = {
            _connection_device_key(port.device): _serial_port_autodetect_rank(port)
            for port in self._serial_port_discovery.get_available_ports()
        }
        return [port for port in comports if ranks.get(_connection_device_key(port.device), 0) >= _FLIGHT_CONTROLLER_RANK]

    def _try_bootloader_connection(self, comport: mavutil.SerialPort | ListPortInfo) -> bool:
        """
        Accept a serial port that answers only with the bootloader and has a stable USB identity.

        The port is probed with the bootloader protocol at the bootloader's own baudrate and then
        released, so the firmware upload can open it again. On success the connection has no MAVLink
        master, and the board ID reported by the bootloader is exposed as the APJ board ID.

        Args:
            comport: Serial port to probe. Its device is used as-is.

        Returns:
            bool: True if a bootloader answered and the connection state was set.

        """
        try:
            identity = capture_serial_device_identity(comport.device)
        except OSError as exc:
            logging_debug("Could not enumerate USB ports for bootloader probe on %s: %s", comport.device, exc)
            return False
        if identity is None:
            logging_debug("No unique USB identity for bootloader probe on %s", comport.device)
            return False
        try:
            transport = open_serial_transport(comport.device, self.BOOTLOADER_PROBE_BAUDRATE, self.BOOTLOADER_PROBE_TIMEOUT)
        except (SerialException, OSError) as exc:
            logging_debug(_("Bootloader probe could not open %s: %s"), comport.device, exc)
            return False
        client = BootloaderClient(transport, timeout=self.BOOTLOADER_PROBE_TIMEOUT)
        try:
            bootloader_info = client.identify()
        except (FirmwareUploadError, SerialException, OSError) as exc:
            logging_debug(_("No bootloader answered on %s: %s"), comport.device, exc)
            return False
        finally:
            client.close()
        self.comport = comport
        self.info.apj_board_id = str(bootloader_info.board_id)
        self.info.firmware_type = str(",".join(APJ_BOARD_ID_NAME_DICT.get(bootloader_info.board_id, [_("Unknown")])))
        self.bootloader_device_identity = identity
        self.bootloader_only = True
        logging_info(_("Bootloader-only flight controller detected on %s"), comport.device)
        return True

    def _create_mavlink_connection(
        self,
        device: str,
        baudrate: int = 115200,
        timeout: int = 5,
        retries: int = 3,
        progress_callback: Callable[[int, int], None] | None = None,
    ) -> Union["MavlinkConnection", None]:
        """
        Factory method for creating MAVLink connections.

        This method can be overridden in tests to inject mock connections.

        Args:
            device: Device string (serial port, TCP, UDP address, etc.)
            baudrate: Baud rate for serial connections
            timeout: Connection timeout in seconds
            retries: Number of connection retries
            progress_callback: Optional callback for progress updates

        Returns:
            mavutil.mavlink_connection: The MAVLink connection object

        """
        return self._mavlink_connection_factory.create(
            device=device,
            baudrate=baudrate,
            timeout=timeout,
            retries=retries,
            progress_callback=progress_callback,
        )

    def _detect_vehicles_from_heartbeats(
        self,
        timeout: int,
        return_after_first_heartbeat: bool = False,
        expected_target: tuple[int, int] | None = None,
        expected_uid: str = "",
    ) -> dict[tuple[int, int], Any]:
        """
        Detect all vehicles by collecting HEARTBEAT messages within timeout period.

        Args:
            timeout: Time in seconds to wait for HEARTBEAT messages.
            return_after_first_heartbeat: Stop when a supported vehicle responds.
            expected_target: Ignore other vehicles while waiting for a reboot.
            expected_uid: Identify the original hardware if it boots at an unexpected address.

        Returns:
            dict[tuple[int, int], Any]: Dictionary mapping (system_id, component_id) to HEARTBEAT message

        """
        start_time = time_time()
        detected_vehicles: dict[tuple[int, int], Any] = {}
        alternatives: dict[tuple[int, int], Any] = {}
        while time_time() - start_time < timeout:
            try:
                m = (
                    self.master.recv_match(  # pyright: ignore[reportAttributeAccessIssue]
                        type="HEARTBEAT", blocking=False
                    )
                    if self.master
                    else None
                )
            except TypeError:
                # pymavlink internals may occasionally raise TypeError while
                # processing incoming messages (e.g. message dicts not fully
                # initialized). Treat this as a transient error and keep polling
                # until we either get a message or timeout.
                time_sleep(self.HEARTBEAT_POLL_DELAY)
                continue
            if m is None:
                time_sleep(self.HEARTBEAT_POLL_DELAY)
                continue
            sysid = m.get_srcSystem()
            compid = m.get_srcComponent()
            if expected_target and expected_target[0] > 0:
                if expected_target[1] not in (0, compid):
                    continue
                if sysid != expected_target[0]:
                    if expected_uid and sysid > 0 and m.autopilot == mavlink.MAV_AUTOPILOT_ARDUPILOTMEGA:
                        alternatives[(sysid, compid)] = m
                    continue
            detected_vehicles[(sysid, compid)] = m
            logging_debug(_("Detected vehicle %u:%u (autopilot=%u, type=%u)"), sysid, compid, m.autopilot, m.type)
            if return_after_first_heartbeat and m.autopilot == mavlink.MAV_AUTOPILOT_ARDUPILOTMEGA:
                return detected_vehicles

        if not detected_vehicles and alternatives:
            return self._find_original_hardware(alternatives, expected_uid, timeout)
        return detected_vehicles

    def _find_original_hardware(
        self, candidates: dict[tuple[int, int], Any], expected_uid: str, timeout: int
    ) -> dict[tuple[int, int], Any]:
        """Check alternate boot addresses within one budget before binding any of them."""
        deadline = monotonic() + timeout
        for target, heartbeat in candidates.items():
            remaining = deadline - monotonic()
            if remaining <= 0:
                break
            version = self._request_autopilot_version(target, min(remaining, self.AUTOPILOT_ADDRESS_PROBE_TIMEOUT))
            if version is not None and self.info.hardware_uid_from_version(version) == expected_uid:
                return {target: heartbeat}
        return {}

    def _select_supported_autopilot(self, detected_vehicles: dict[tuple[int, int], Any]) -> str:
        """
        Select a supported autopilot from detected vehicles.

        Args:
            detected_vehicles: Dictionary mapping (system_id, component_id) to HEARTBEAT message

        Returns:
            str: Error message if no supported autopilot found, empty string on success

        """
        if not detected_vehicles:
            self._heartbeat_missing = True
            return _("No MAVLink heartbeat received, connection failed.")

        for (sysid, compid), m in detected_vehicles.items():
            self.info.set_autopilot(m.autopilot)
            if self.info.is_supported:
                self._bind_autopilot_address((sysid, compid))
            else:
                self.info.set_system_id_and_component_id(str(sysid), str(compid))
            logging_debug(
                _("Connection established with systemID %s, componentID %s."), self.info.system_id, self.info.component_id
            )
            if self.info.is_supported:
                self._clear_diagnostics()
                msg = _("Autopilot type {self.info.autopilot}")
                logging_info(msg.format(**locals()))
                self.info.set_type(m.type)
                msg = _("Vehicle type: {self.info.mav_type} running {self.info.vehicle_type} firmware")
                logging_info(msg.format(**locals()))
                return ""  # Success
            msg = _("Unsupported autopilot type {self.info.autopilot}")
            logging_info(msg.format(**locals()))

        return _("No supported autopilots found")

    def _bind_autopilot_address(self, target: tuple[int, int]) -> None:
        """Keep the selected identity and pymavlink's per-system cache on the same address."""
        system_id, component_id = target
        self.info.set_system_id_and_component_id(str(system_id), str(component_id))
        if self.master is not None and system_id > 0:
            self.master.target_system = system_id
            self.master.target_component = component_id

    @staticmethod
    def _matches_source(packet: object, system_id: int, component_id: int = 0) -> bool:
        """Match any component for an occupancy check, or a specific one for identity verification."""
        source = message_source(packet)
        if source is None:
            return False
        system, component = source
        return system == system_id and component_id in (0, component)

    def autopilot_address_in_use(self, target: tuple[int, int]) -> bool:
        """Check the GCS and traffic from every component using the proposed system ID."""
        master = self.master
        if master is None:
            return False
        system_id = target[0]
        if system_id in (master.source_system, master.mav.srcSystem):
            return True
        state = getattr(master, "sysid_state", {}).get(system_id)
        if state is not None:
            cutoff = time_time() - self.RECENT_SYSTEM_TRAFFIC_SECONDS
            # pymavlink also copies radio packets into every system's cache.
            for packet in tuple(state.messages.values()):
                if self._matches_source(packet, system_id) and getattr(packet, "_timestamp", 0) >= cutoff:
                    return True

        self._request_message(mavlink.MAVLINK_MSG_ID_AUTOPILOT_VERSION, target=target)
        deadline = monotonic() + self.AUTOPILOT_ADDRESS_PROBE_TIMEOUT
        while (remaining := deadline - monotonic()) > 0:
            if is_not(self.master, master):
                return False
            packet = master.recv_match(type=None, blocking=True, timeout=remaining)
            if packet is None:
                break
            if self._matches_source(packet, system_id):
                return True
        return False

    def confirm_autopilot_address(self, target: tuple[int, int]) -> bool:
        """Switch the live address only after the original hardware answers at the new one."""
        master = self.master
        uid = self.info.hw_unique_id
        if master is None or not uid:
            return False
        # A request queued just after PARAM_SET can reach the board before its send loop applies the new ID.
        for _attempt in range(3):
            message = self._request_autopilot_version(target, self.AUTOPILOT_ADDRESS_PROBE_TIMEOUT)
            if self.master is not master:
                return False
            if message is not None:
                if self.info.hardware_uid_from_version(message) != uid:
                    return False
                self._bind_autopilot_address(target)
                return True
        return False

    def _request_autopilot_version(self, target: tuple[int, int], timeout: float) -> MAVLink_autopilot_version_message | None:
        """Read a version response from the addressed autopilot within one deadline."""
        master = self.master
        if master is None:
            return None
        self._request_message(mavlink.MAVLINK_MSG_ID_AUTOPILOT_VERSION, target=target)
        deadline = monotonic() + timeout
        system_id, component_id = target
        while (remaining := deadline - monotonic()) > 0:
            if is_not(self.master, master):
                return None
            message = master.recv_match(type="AUTOPILOT_VERSION", blocking=True, timeout=remaining)
            if message is None or is_not(self.master, master):
                return None
            if not isinstance(system_id, int) or system_id <= 0:
                return message
            if self._matches_source(message, system_id, component_id):
                return message
        return None

    def _retrieve_autopilot_version_and_banner(self, timeout: int, *, expected_uid: str = "") -> str:
        """
        Request and process autopilot version and banner information.

        Args:
            timeout: Timeout in seconds for receiving messages
            expected_uid: Hardware UID of the original controller during a reconnect, when known.

        Returns:
            str: Error message if processing failed, empty string on success

        """
        # Request banner and collect messages
        self._request_banner()
        self._banner_text_buffer.clear()
        banner_msgs = self._receive_banner_text()

        m = self._request_autopilot_version(autopilot_request_target(self.info, self.master), timeout)
        if expected_uid and m is not None and self.info.hardware_uid_from_version(m) != expected_uid:
            return _("The connected flight controller has a different or unknown hardware ID. Waiting for the original FC.")
        return self._process_autopilot_version(m, banner_msgs)

    def _request_banner(self) -> None:
        """Request banner information from the flight controller."""
        # https://mavlink.io/en/messages/ardupilotmega.html#MAV_CMD_DO_SEND_BANNER
        if self.master is not None:
            # Note: Don't wait for ACK here as banner requests are fire-and-forget
            # and we handle the response via STATUS_TEXT messages
            self.master.mav.command_long_send(  # pyright: ignore[reportAttributeAccessIssue]
                self.master.target_system,  # pyright: ignore[reportAttributeAccessIssue]
                self.master.target_component,  # pyright: ignore[reportAttributeAccessIssue]
                mavlink.MAV_CMD_DO_SEND_BANNER,
                # pylint: disable=duplicate-code
                0,
                0,
                0,
                0,
                0,
                0,
                0,
                0,
                # pylint: enable=duplicate-code
            )

    def _receive_banner_text(self) -> list[str]:
        """
        Starts listening for STATUS_TEXT MAVLink messages.

        Returns:
            list[str]: List of banner text messages received

        """
        start_time = time_time()
        self._receiving_banner = True
        try:
            while self.master:
                # The packet hook assembles and routes complete banner messages.
                while (
                    self.master.recv_match(type="STATUSTEXT", blocking=False)  # pyright: ignore[reportAttributeAccessIssue]
                    is not None
                ):
                    pass
                time_sleep(0.1)
                if time_time() - start_time > self.BANNER_RECEIVE_TIMEOUT:
                    break
        finally:
            self._receiving_banner = False
        return self.banner_text_buffer

    def _request_message(self, message_id: int, *, target: tuple[int, int] | None = None) -> None:
        """
        Request a specific message from the flight controller.

        Args:
            message_id: MAVLink message ID to request
            target: Optional address for a controller identity probe.

        """
        if self.master is not None:
            # Note: Don't wait for ACK here as this is used internally for autopilot version requests
            # and the response comes as the requested message itself
            self.master.mav.command_long_send(  # pyright: ignore[reportAttributeAccessIssue]
                *(target if target is not None else autopilot_request_target(self.info, self.master)),
                mavlink.MAV_CMD_REQUEST_MESSAGE,
                0,  # confirmation
                message_id,
                0,
                0,
                0,
                0,
                0,
                0,
            )

    def _get_connection_error_guidance(self, error: Exception, device: str) -> str:
        """
        Provides guidance based on the type of connection error.

        Args:
            error (Exception): The exception that occurred during connection.
            device (str): The device path or connection string.

        Returns:
            str: Guidance message specific to the error type, or empty string if no specific guidance.

        """
        # PySerial can wrap the underlying PermissionError in SerialException before
        # the MAVLink factory wraps it again in ConnectionError.
        error_text = str(error).lower()
        is_linux_serial_device = sys_platform == "linux" and "/dev/" in device
        permission_denied = isinstance(error, PermissionError) or "permission denied" in error_text
        if permission_denied and is_linux_serial_device:
            return _(
                "Permission denied accessing the serial port. This is common on Linux systems.\n"
                "To fix this issue, add your user to the 'dialout' group with the following command:\n"
                "    sudo adduser $USER dialout\n"
                "Then log out and log back in for the changes to take effect."
            )

        device_busy = "device or resource busy" in error_text
        if device_busy and is_linux_serial_device:
            return _(
                "The serial port is already in use by another application.\n"
                "Close other ground-control or serial-monitoring applications, then try again.\n"
                "To find the process using the port, run:\n"
                "    lsof {device}\n"
                "or:\n"
                "    fuser {device}"
            ).format(device=device)

        return ""

    def _extract_chibios_version_from_banner(self, banner_msgs: list[str]) -> tuple[str, int | None]:
        """
        Extract ChibiOS version and its index from banner messages.

        Args:
            banner_msgs: List of banner messages received from flight controller

        Returns:
            tuple[str, Optional[int]]: (os_custom_version, os_custom_version_index)
                os_custom_version is the extracted ChibiOS version string
                os_custom_version_index is the index where ChibiOS version was found, or None

        """
        os_custom_version = ""
        os_custom_version_index = None

        for i, msg in enumerate(banner_msgs):
            if "ChibiOS:" in msg:
                parts = msg.split(" ", 1)
                os_custom_version = parts[1].strip() if len(parts) > 1 else ""
                hash_len1 = max(7, len(os_custom_version) - 1)
                hash_len2 = max(7, len(self.info.os_custom_version) - 1)
                hash_len = min(hash_len1, hash_len2)
                if os_custom_version[:hash_len] != self.info.os_custom_version[:hash_len]:
                    logging_warning(
                        _("ChibiOS version mismatch: %s (BANNER) != %s (AUTOPILOT_VERSION)"),
                        os_custom_version,
                        self.info.os_custom_version,
                    )
                os_custom_version_index = i
                continue
            logging_debug("FC banner %s", msg)

        return os_custom_version, os_custom_version_index

    def _extract_firmware_type_from_banner(self, banner_msgs: list[str], os_custom_version_index: int | None) -> str:
        """
        Extract firmware type from banner messages.

        Args:
            banner_msgs: List of banner messages received from flight controller
            os_custom_version_index: Index where ChibiOS version was found, or None

        Returns:
            str: The extracted firmware type (e.g., "ArduCopter", "ArduPlane")

        """
        firmware_type = ""

        # Try to extract from message after ChibiOS version
        if os_custom_version_index is not None and os_custom_version_index + 1 < len(banner_msgs):
            firmware_type_banner_substrings = banner_msgs[os_custom_version_index + 1].split(" ")
            if len(firmware_type_banner_substrings) >= 3:
                firmware_type = firmware_type_banner_substrings[0]

        # Fallback: try first banner message (for SITL or systems without ChibiOS)
        elif banner_msgs:
            firmware_type_banner_substrings = banner_msgs[0].split(" ")
            if len(firmware_type_banner_substrings) >= 1 and firmware_type_banner_substrings[0].strip():
                firmware_type = firmware_type_banner_substrings[0].strip()

        return firmware_type

    @staticmethod
    def _extract_vehicle_type_from_banner(banner_msgs: list[str]) -> str:
        """
        Extract the vehicle type named by the firmware version banner line.

        The firmware version line can precede the ChibiOS and board identification lines,
        so it is searched independently of the board name.

        Args:
            banner_msgs: List of banner messages received from flight controller

        Returns:
            str: "ArduPlane" when the banner reports Plane firmware, empty string otherwise

        """
        for message in banner_msgs:
            if message.startswith("ArduPlane V"):
                return "ArduPlane"
        return ""

    def _populate_flight_controller_info(self, m: MAVLink_autopilot_version_message) -> None:
        """
        Populate flight controller info from AUTOPILOT_VERSION message.

        Args:
            m: The AUTOPILOT_VERSION MAVLink message

        """
        self.info.set_capabilities(m.capabilities)
        self.info.set_flight_sw_version(m.flight_sw_version)
        self.info.set_usb_vendor_and_product_ids(m.vendor_id, m.product_id)  # must be done before set_board_version()
        self.info.set_board_version(m.board_version)
        self.info.set_flight_custom_version(m.flight_custom_version)
        self.info.set_os_custom_version(m.os_custom_version)
        self.info.hw_unique_id = self.info.hardware_uid_from_version(m)

    def _process_autopilot_version(self, m: MAVLink_autopilot_version_message | None, banner_msgs: list[str]) -> str:
        """
        Process AUTOPILOT_VERSION message and banner messages to extract flight controller info.

        Args:
            m: The AUTOPILOT_VERSION MAVLink message, or None if not received
            banner_msgs: List of banner messages received from flight controller

        Returns:
            str: Error message if processing failed, empty string on success

        """
        if m is None:
            return _(
                "No AUTOPILOT_VERSION MAVLink message received, connection failed.\n"
                "Only ArduPilot versions newer than 4.3.8 are supported.\n"
                "Make sure parameter SERIAL0_PROTOCOL is set to 2"
            )

        # Populate basic flight controller info from AUTOPILOT_VERSION message
        self._populate_flight_controller_info(m)

        # Extract ChibiOS version from banner messages
        _os_custom_version, os_custom_version_index = self._extract_chibios_version_from_banner(banner_msgs)

        # Extract firmware type from banner messages
        firmware_type = self._extract_firmware_type_from_banner(banner_msgs, os_custom_version_index)
        self.info.banner_vehicle_type = self._extract_vehicle_type_from_banner(banner_msgs)

        # Update firmware type if found and different from AUTOPILOT_VERSION
        if firmware_type and firmware_type != self.info.firmware_type:
            if firmware_type not in self.info.firmware_type:
                logging_debug(
                    _("FC firmware type mismatch: %s (BANNER) != %s (AUTOPILOT_VERSION)"),
                    firmware_type,
                    self.info.firmware_type,
                )
            self.info.firmware_type = firmware_type  # force the one from the banner because it is more reliable

        return ""

    @staticmethod
    @no_type_check
    def get_serial_ports() -> list[ListPortInfo]:  # pyright: ignore[reportGeneralTypeIssues]
        """
        Get all available serial ports.

        Returns:
            list[ListPortInfo]: List of available serial ports

        """
        return list(serial.tools.list_ports.comports())

    def get_network_ports(self) -> list[str]:
        """
        Get available network ports.

        Returns:
            list[str]: List of network connection strings

        """
        return self._network_ports

    # pylint: disable=duplicate-code
    def _auto_detect_serial(self) -> list[mavutil.SerialPort]:
        """
        Enumerate and rank unconfirmed connection candidates without opening ports.

        Returns:
            list[mavutil.SerialPort]: Candidates in reverse attempt order for connect().

        """
        preferred_ports = [
            "*FTDI*",
            "*3D*",
            "*USB_to_UART*",
            "*Ardu*",
            "*PX4*",
            "*Hex_*",
            "*ProfiCNC*",
            "*Cube*",
            "*CUAV*",
            "*Holybro_*",
            "*mRo*",
            "*FMU*",
            "*Swift-Flyer*",
            "*Serial*",
            "*CubePilot*",
            "*Qiotek*",
            "*Matek*",
        ]

        serial_list: list[mavutil.SerialPort] = [
            mavutil.SerialPort(device=connection[0], description=connection[1])
            for connection in self._connection_tuples
            if connection[1] and "mavlink" in connection[1].lower()
        ]

        explicit_mavlink_devices = {_connection_device_key(port.device) for port in serial_list}
        # Both discovery APIs read OS metadata without opening serial ports.
        # PySerial supplies VID/PID; PyMAVLink also finds POSIX by-id paths.
        available_ports = self._serial_port_discovery.get_available_ports()
        usb_metadata_ranks = {
            _connection_device_key(port.device): _serial_port_autodetect_rank(port) for port in available_ports
        }
        pymavlink_ports = mavutil.auto_detect_serial(preferred_list=preferred_ports)
        pymavlink_detected_devices = {_connection_device_key(port.device) for port in pymavlink_ports}
        mavlink_interfaces = {
            _connection_device_key(port.device)
            for port in available_ports
            if "mavlink" in f"{port.description} {port.product} {port.interface}".casefold()
        }
        detected_devices = {_connection_device_key(port.device) for port in serial_list}
        # Keep every interface and unknown device as a fallback. Deduplicate
        # only aliases of the same port, not ports with the same USB IDs.
        for port in [*pymavlink_ports, *available_ports]:
            resolved_device = _connection_device_key(port.device)
            if resolved_device not in detected_devices:
                serial_list.append(mavutil.SerialPort(device=port.device, description=str(port.description)))
                detected_devices.add(resolved_device)

        # connect() reverses this list. Prefer known FC IDs, then FC descriptions,
        # telemetry adapters, PyMAVLink candidates, and finally unknown ports.
        # Within a tier, prefer a named MAVLink interface, then the last endpoint
        # in natural port order (COM10 follows COM9).
        def candidate_rank(port: mavutil.SerialPort) -> tuple[int, bool, ListPortInfo]:
            resolved_device = _connection_device_key(port.device)
            rank = max(
                usb_metadata_ranks.get(resolved_device, 0),
                4 if resolved_device in explicit_mavlink_devices else int(resolved_device in pymavlink_detected_devices),
            )
            return rank, resolved_device in mavlink_interfaces, ListPortInfo(port.device, skip_link_detection=True)

        serial_list.sort(key=candidate_rank)
        return serial_list

    # pylint: enable=duplicate-code

    def create_connection_with_retry(  # noqa: PLR0915 # pylint: disable=too-many-arguments, too-many-positional-arguments, too-many-locals, too-many-branches, too-many-statements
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
        Attempts to create a connection to the flight controller with retries.

        This method attempts to establish a connection to the flight controller using the
        provided device connection string. It will retry the connection attempt up to the
        specified number of retries if the initial attempt fails. The method also supports
        a progress callback to report the progress of the connection attempt.

        Args:
            progress_callback (callable, optional): A callback function to report the progress
                                                    of the connection attempt. Default is None.
            retries (int, optional): PyMAVLink retries, or reconnect attempts when reconnecting. Default is 3.
            timeout (int, optional): The timeout in seconds for each connection attempt. Default is 5.
            baudrate (int, optional): The baud rate for the connection. Default is DEFAULT_BAUDRATE.
            log_errors (bool): log errors.
            reconnect_progress_callback: Optional reset/reconnect UI progress callback.
            is_reconnect: Use reconnect retry behavior even without a UI callback.
            expected_target: Restrict discovery to the rebooted controller when known.
            expected_uid: Verify the original controller's hardware identity before reconnecting.

        Returns:
            str: An error message if the connection fails after all retries, otherwise an empty string
                indicating a successful connection.

        """
        self._active_baudrate = baudrate
        comport = self.comport
        if comport is None or comport.device == DEVICE_FC_PARAM_FROM_FILE:
            # will read parameters from a params.param file instead of a from a flight controller
            return ""
        if comport.device.startswith("udp") or comport.device.startswith("tcp"):
            logging_info(_("Will connect to %s"), comport.device)
        else:
            logging_info(_("Will connect to %s @ %u baud"), comport.device, baudrate)
        reconnecting = is_reconnect or reconnect_progress_callback is not None
        attempts = max(1, retries) if reconnecting else 1
        attempt = 1
        while True:
            self._heartbeat_missing = False
            retryable_failure = True
            try:
                if attempt > 1 and (serial_number := getattr(comport, "serial_number", None)):
                    ports = self._serial_port_discovery.get_available_ports()
                    comport = next((port for port in ports if port.serial_number == serial_number), comport)
                    self.comport = comport
                if comport is None:
                    msg = "No flight controller connection port selected."
                    raise ConnectionError(msg)
                if reconnect_progress_callback:
                    attempt_progress = 30 + int((attempt - 1) * 40 / max(1, attempts - 1))
                    reconnect_progress_callback(attempt_progress, 100)
                self._radio_status.close()
                self.master = self._create_mavlink_connection(
                    device=comport.device,
                    baudrate=baudrate,
                    timeout=timeout,
                    retries=1 if reconnecting else retries,
                    progress_callback=progress_callback,
                )
                logging_debug(_("Waiting for MAVLink heartbeats..."))
                if not self.master:
                    msg = f"Failed to create mavlink connect to {comport.device}"
                    raise ConnectionError(msg)
                self._register_status_text_hook(self.master)
                # Only reboot workflows may look for the board at an alternate address.
                detected_vehicles = self._detect_vehicles_from_heartbeats(
                    timeout,
                    reconnecting or expected_target is not None,
                    expected_target=expected_target,
                    expected_uid=expected_uid if reconnecting else "",
                )
                if not detected_vehicles:
                    error = self._select_supported_autopilot(detected_vehicles)
                    raise ConnectionError(error)
                error = self._select_supported_autopilot(detected_vehicles)
                if error:
                    self.disconnect()
                    if reconnecting:
                        raise ConnectionError(error)
                    return error
                retryable_failure = bool(expected_uid)
                if reconnect_progress_callback:
                    reconnect_progress_callback(90, 100)
                error = self._retrieve_autopilot_version_and_banner(timeout, expected_uid=expected_uid)
                if error:
                    if reconnecting and expected_uid:
                        raise ConnectionError(error)
                    self.disconnect()
                    return error
                if reconnect_progress_callback:
                    reconnect_progress_callback(100, 100)
                return ""
            except (ConnectionError, SerialException, PermissionError, ConnectionRefusedError) as error:
                self.disconnect()
                if reconnecting and retryable_failure and not isinstance(error, PermissionError) and attempt < attempts:
                    logging_debug(
                        _("Connection attempt %d/%d failed: %s. Retrying in %.1f seconds."),
                        attempt,
                        attempts,
                        error,
                        self.CONNECTION_RETRY_DELAY,
                    )
                    time_sleep(self.CONNECTION_RETRY_DELAY)
                    attempt += 1
                    continue
                if log_errors:
                    logging_warning(_("Connection failed: %s"), error)
                    logging_error(_("Failed to connect after %d attempts."), attempt)
                error_message = str(error)
                guidance = self._get_connection_error_guidance(error, self.comport.device if self.comport else "")
                if guidance:
                    error_message = f"{error_message}\n\n{guidance}"
                return error_message

    def get_connection_tuples(self) -> list[tuple[str, str]]:
        """
        Get list of available connection strings as (device, description) tuples.

        Returns:
            list[tuple[str, str]]: List of (device, description) tuples

        """
        return self._connection_tuples

    @property
    def comport_device(self) -> str:
        """Get the device string of the current comport."""
        if self.comport is None:
            return ""
        return str(getattr(self.comport, "device", ""))

    @property
    def baudrate(self) -> int:
        """Get the default baud rate for serial connections."""
        return self._baudrate

    @property
    def active_baudrate(self) -> int:
        """Get the baud rate used for the current or most recent serial session."""
        return self._active_baudrate

    def set_master_for_testing(
        self,
        master: Optional["MavlinkConnection"],
    ) -> None:
        """
        Set the MAVLink connection for testing purposes.

        WARNING: This is a testing-only method. Do not use in production code.
        Use connect() instead for proper connection establishment.

        This method properly initializes the connection state including setting
        the master connection object. Unlike direct property assignment, this
        ensures consistent state initialization.

        Args:
            master: The MAVLink connection object or None

        """
        self._radio_status.close()
        self.master = master
        if master is not None:
            self._register_status_text_hook(master)
        # If setting to None, also clear related state
        if master is None:
            self.comport = None
            self._clear_diagnostics()
