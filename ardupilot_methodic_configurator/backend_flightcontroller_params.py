"""
Flight controller parameter management.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2024-2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

from collections.abc import Callable
from logging import debug as logging_debug
from logging import error as logging_error
from logging import info as logging_info
from logging import warning as logging_warning
from math import nan
from pathlib import Path
from time import monotonic as time_monotonic
from time import sleep as time_sleep
from time import time as time_time
from typing import TYPE_CHECKING, Any, Optional

from pymavlink.dialects.v20 import ardupilotmega as mavlink

from ardupilot_methodic_configurator import _
from ardupilot_methodic_configurator.backend_flightcontroller_connection import DEVICE_FC_PARAM_FROM_FILE
from ardupilot_methodic_configurator.backend_flightcontroller_factory_mavftp import create_mavftp, is_slow_serial_link
from ardupilot_methodic_configurator.backend_mavftp import FtpError
from ardupilot_methodic_configurator.data_model_fc_diagnostics import message_source
from ardupilot_methodic_configurator.data_model_flightcontroller_info import FlightControllerInfo, autopilot_request_target
from ardupilot_methodic_configurator.data_model_par_dict import Par, ParDict, validate_param_name

# Type hint for connection manager to avoid circular imports
if TYPE_CHECKING:
    from ardupilot_methodic_configurator.backend_flightcontroller_protocols import (
        FlightControllerConnectionProtocol,
        MavlinkConnection,
    )


class InvalidParamNameError(ValueError):
    """Raised when a parameter name fails ArduPilot MAVLink name validation."""


class _ProgressReporter:  # pylint: disable=too-few-public-methods
    """Safely report progress and disable a callback after its first failure."""

    def __init__(self, callback: Callable[[int, int], None] | None) -> None:
        self.callback = callback

    def __call__(self, current: int, total: int) -> None:
        """Report progress without allowing callback failures to interrupt a transfer."""
        if self.callback is None:
            return
        try:
            self.callback(current, total)
        except Exception as error:  # pylint: disable=broad-exception-caught
            logging_warning(
                _("Parameter download progress update failed: %(error)s"),
                {"error": str(error)},
            )
            self.callback = None


class FlightControllerParams:
    """
    Manages flight controller parameter operations.

    This class handles all parameter-related operations:
    - Downloading parameters (via MAVLink or MAVFTP)
    - Setting individual parameters
    - Fetching individual parameters
    - Resetting all parameters to defaults
    """

    # Parameter operation timeout constants
    PARAM_SET_PROPAGATION_DELAY: float = 0.5
    FILE_SYNC_DELAY: float = 0.3
    PARAM_FETCH_POLL_DELAY: float = 0.01
    PARAM_RESET_TIMEOUT: float = 10.0
    MAVFTP_GETPARAMS_TIMEOUT: float = 40.0
    MAVFTP_GETPARAMS_TELEMETRY_TIMEOUT: float = 120.0
    MAV_PARAM_ERROR_DOES_NOT_EXIST: int = 1
    PARAM_PRESENCE_BATCH_SIZE: int = 10

    def __init__(
        self,
        connection_manager: Optional["FlightControllerConnectionProtocol"] = None,
        fc_parameters: dict[str, float] | None = None,  # to simplify testing/mocking
    ) -> None:
        """
        Initialize the parameter manager.

        Args:
            connection_manager: Connection manager to get master/info/comport from
            fc_parameters: Shared parameter dictionary (if None, creates new one)

        """
        if connection_manager is None:
            msg = "connection_manager is required"
            raise ValueError(msg)
        self._connection_manager: FlightControllerConnectionProtocol = connection_manager
        # Use provided fc_parameters dict or create new one
        self.fc_parameters: dict[str, float] = fc_parameters if fc_parameters is not None else {}
        self.download_complete = False
        self._default_system_id: tuple[MavlinkConnection, str | tuple[int, int], int] | None = None

    def _is_current(self, master: "MavlinkConnection", target: tuple[int, int]) -> bool:
        """A transport may be replaced or retargeted while a request is in flight."""
        return self.master is master and autopilot_request_target(self.info, master) == target

    @property
    def default_system_id(self) -> int | None:
        """Return the factory address downloaded for this controller, including OEM overrides."""
        if self._default_system_id is None:
            return None
        master, identity, system_id = self._default_system_id
        # A verified live address change preserves the hardware identity.
        current = self.info.hw_unique_id or autopilot_request_target(self.info, master)
        return system_id if self.master is master and current == identity else None

    @property
    def master(self) -> Optional["MavlinkConnection"]:
        """Get master connection."""
        return self._connection_manager.master

    @property
    def info(self) -> FlightControllerInfo:
        """Get flight controller info."""
        return self._connection_manager.info

    @property
    def comport_device(self) -> str:
        """Get comport device string."""
        return self._connection_manager.comport_device

    @staticmethod
    def _is_from_flight_controller(message: object, target: tuple[int, int]) -> bool:
        """Return False for a packet another system or component on the link sent; accept packets with no source."""
        source = message_source(message)
        if source is None:
            # Only the in-package fake and test transports deliver packets without a source.
            return True
        target_system, target_component = target
        if not isinstance(target_system, int) or target_system <= 0:
            return True
        if not isinstance(target_component, int) or target_component <= 0:
            return source[0] == target_system
        return source == target

    def _cache_download(self, parameters: dict[str, float]) -> None:
        """Only a successful full download establishes which parameters are missing."""
        self.fc_parameters = parameters
        self.download_complete = bool(parameters)

    def download_params(
        self,
        progress_callback: Callable[[int, int], None] | None = None,
        parameter_values_filename: Path | None = None,
        parameter_defaults_filename: Path | None = None,
        *,
        response_timeout: float | None = None,
        cancellation_requested: Callable[[], bool] | None = None,
    ) -> tuple[dict[str, float], ParDict]:
        """
        Requests all flight controller parameters from a MAVLink connection.

        Args:
            progress_callback: A callback function to report download progress
            parameter_values_filename: The filename to save the parameter values
            parameter_defaults_filename: The filename to save the parameter defaults
            response_timeout: Optional maximum response wait in seconds for either download protocol
            cancellation_requested: Optional shutdown check; cancelled downloads do not update cached values

        Returns:
            tuple[dict[str, float], ParDict]: (parameter_values, default_parameters)
                parameter_values is a dictionary of parameter name to value
                default_parameters is a ParDict of default parameter values

        """
        master = self.master
        if (cancellation_requested is not None and cancellation_requested()) or (
            master is None and self.comport_device != DEVICE_FC_PARAM_FROM_FILE
        ):
            return {}, ParDict()
        if master is None:
            filename = "params.param"
            logging_warning(_("Testing active, will load all parameters from the %s file"), filename)
            par_dict_with_comments = ParDict.from_file(filename)
            param_dict = {k: v.value for k, v in par_dict_with_comments.items()}
            self._cache_download(param_dict)
            return param_dict, ParDict()

        target = autopilot_request_target(self.info, master)
        progress_reporter = _ProgressReporter(progress_callback)

        # Check if MAVFTP is supported
        if self.info.is_mavftp_supported:
            logging_info(_("MAVFTP is supported by the %s flight controller"), self.comport_device)

            param_dict, default_param_dict = self._download_params_via_mavftp(
                progress_reporter,
                parameter_values_filename,
                parameter_defaults_filename,
                response_timeout=response_timeout,
                cancellation_requested=cancellation_requested,
            )
            if (cancellation_requested is not None and cancellation_requested()) or not self._is_current(master, target):
                return {}, ParDict()
            if param_dict:
                self._cache_download(param_dict)
                default = default_param_dict.get("MAV_SYSID") or default_param_dict.get("SYSID_THISMAV")
                self._default_system_id = None
                if default is not None and 1 <= default.value <= 255 and default.value == int(default.value):
                    self._default_system_id = master, self.info.hw_unique_id or target, int(default.value)
                return param_dict, default_param_dict
            logging_info(_("MAVFTP parameter download failed on the %s, fallback to MAVLink"), self.comport_device)
        else:
            logging_info(_("MAVFTP is not supported by the %s flight controller, fallback to MAVLink"), self.comport_device)
        param_dict, download_complete = self._download_params_via_mavlink(
            progress_reporter,
            response_timeout=10.0 if response_timeout is None else response_timeout,
            cancellation_requested=cancellation_requested,
        )
        if (
            not download_complete
            or (cancellation_requested is not None and cancellation_requested())
            or not self._is_current(master, target)
        ):
            logging_error(_("Incomplete parameter download from the %s flight controller"), self.comport_device)
            return {}, ParDict()
        self._cache_download(param_dict)
        if parameter_values_filename is not None and param_dict:
            ParDict({name: Par(value) for name, value in param_dict.items()}).export_to_param(str(parameter_values_filename))
        return param_dict, ParDict()

    def _download_params_via_mavlink(
        self,
        progress_callback: Callable[[int, int], None] | None = None,
        *,
        response_timeout: float = 10.0,
        cancellation_requested: Callable[[], bool] | None = None,
    ) -> tuple[dict[str, float], bool]:
        """
        Requests all flight controller parameters via MAVLink PARAM_REQUEST_LIST.

        Gets parameters via PARAM_REQUEST_LIST and PARAM_VALUE messages

        Args:
            progress_callback: A callback function to report download progress
            response_timeout: Maximum wait without a new parameter, in seconds
            cancellation_requested: Optional shutdown check, polled at least every 0.1 seconds

        Returns:
            A tuple containing the parameter dictionary and whether all advertised
            parameters were received.

        """
        progress_reporter = (
            progress_callback if isinstance(progress_callback, _ProgressReporter) else _ProgressReporter(progress_callback)
        )
        logging_debug(_("Will fetch all parameters from the %s flight controller"), self.comport_device)

        # Dictionary to store parameters
        parameters: dict[str, float] = {}

        # Request all parameters
        master = self.master
        if master is None or (cancellation_requested is not None and cancellation_requested()):
            return parameters, False

        target = autopilot_request_target(self.info, master)
        master.mav.param_request_list_send(*target)

        expected_count = None
        indices: dict[int, str] = {}
        progress_deadline = time_monotonic() + response_timeout
        try:
            # Loop to receive all parameters
            while True:
                remaining = progress_deadline - time_monotonic()
                if (
                    remaining <= 0
                    or (cancellation_requested is not None and cancellation_requested())
                    or not self._is_current(master, target)
                ):
                    return parameters, False
                # Bound every receive by the deadline; poll recovery shutdown in short slices.
                m = master.recv_match(
                    type="PARAM_VALUE",
                    blocking=True,
                    timeout=min(0.1, remaining) if cancellation_requested is not None else remaining,
                )
                if (cancellation_requested is not None and cancellation_requested()) or not self._is_current(master, target):
                    break
                if m is None and cancellation_requested is None:
                    break
                if m is None or not self._is_from_flight_controller(m, target) or not 0 <= m.param_index < m.param_count:
                    continue
                if expected_count is None:
                    expected_count = m.param_count
                param_id = m.param_id.rstrip("\x00")
                if m.param_count != expected_count or indices.get(m.param_index, param_id) != param_id:
                    break
                if m.param_index in indices:
                    continue
                if param_id in parameters:
                    break
                indices[m.param_index] = param_id
                parameters[param_id] = m.param_value
                progress_deadline = time_monotonic() + response_timeout
                logging_debug(_("Received parameter: %s = %s"), param_id, m.param_value)
                progress_reporter(len(parameters), expected_count)
                if expected_count == len(parameters):
                    logging_debug(
                        _("Fetched %d parameter values from the %s flight controller"), expected_count, self.comport_device
                    )
                    return parameters, True
        except Exception as error:  # pylint: disable=broad-except
            logging_error(_("Error: %s"), error)
        return parameters, False

    def _download_params_via_mavftp(
        self,
        progress_callback: Callable[[int, int], None] | None = None,
        parameter_values_filename: Path | None = None,
        parameter_defaults_filename: Path | None = None,
        *,
        response_timeout: float | None = None,
        cancellation_requested: Callable[[], bool] | None = None,
    ) -> tuple[dict[str, float], ParDict]:
        """
        Requests all flight controller parameters via MAVFTP protocol.

        Gets parameters via MAVFTP protocol, which is faster than MAVLink for parameter downloads.

        Args:
            progress_callback: A callback function to report download progress
            parameter_values_filename: The filename to save the parameter values
            parameter_defaults_filename: The filename to save the parameter defaults
            response_timeout: Maximum wait for the MAVFTP parameter response, in seconds.
                Defaults to 120 seconds for slow serial links and 40 seconds otherwise.
            cancellation_requested: Optional shutdown check forwarded to the FTP reply loop

        Returns:
            tuple[dict[str, float], ParDict]: (parameter_values, default_parameters)

        """
        master = self.master
        if master is None or (cancellation_requested is not None and cancellation_requested()):
            return {}, ParDict()
        if not isinstance(progress_callback, _ProgressReporter):
            progress_callback = _ProgressReporter(progress_callback)
        try:
            mavftp = create_mavftp(master, target=autopilot_request_target(self.info, master))
            if cancellation_requested is not None and cancellation_requested():
                return {}, ParDict()
            if response_timeout is None:
                response_timeout = (
                    self.MAVFTP_GETPARAMS_TELEMETRY_TIMEOUT if is_slow_serial_link(master) else self.MAVFTP_GETPARAMS_TIMEOUT
                )

            def get_params_progress_callback(completion: float) -> None:
                if completion is not None:
                    progress_callback(int(completion * 100), 100)

            complete_param_filename = str(parameter_values_filename) if parameter_values_filename else "complete.param"
            default_param_filename = str(parameter_defaults_filename) if parameter_defaults_filename else "00_default.param"
            mavftp.cmd_getparams(
                [complete_param_filename, default_param_filename], progress_callback=get_params_progress_callback
            )
            # On slow links parameter download might take a long time.
            ret = mavftp.process_ftp_reply(
                "getparams", timeout=response_timeout, cancellation_requested=cancellation_requested
            )
            if cancellation_requested is not None and cancellation_requested():
                return {}, ParDict()
            pdict: dict[str, float] = {}
            defdict = ParDict()

            # Add a file sync operation to ensure the file is completely written.
            time_sleep(self.FILE_SYNC_DELAY)
            if ret.error_code == FtpError.Success:
                pdict = {name: data.value for name, data in ParDict.from_file(complete_param_filename).items()}
                defdict = ParDict.from_file(default_param_filename)
            else:
                ret.display_message()

            if pdict:
                progress_callback(100, 100)
            return pdict, defdict
        except Exception as error:  # pylint: disable=broad-exception-caught
            logging_warning(
                _("MAVFTP parameter download failed; falling back to MAVLink: %(error)s"),
                {"error": str(error)},
                exc_info=True,
            )
            return {}, ParDict()

    def set_param(self, param_name: str, param_value: float) -> tuple[bool, str]:
        """
        Set a parameter on the flight controller.

        Note: This method sends the parameter but does NOT wait for confirmation.
        This is an ArduPilot limitation - the parameter_set command does not return an ACK.

        Args:
            param_name: The name of the parameter to set
            param_value: The value to set the parameter to

        Returns:
            tuple[bool, str]: (True, "") if command sent successfully,
                             (False, error_message) if no connection available or invalid parameters

        """
        master = self.master
        if master is None:
            return False, _("No flight controller connection available")

        # Validate parameter name using ArduPilot standards
        is_valid_name, name_error = validate_param_name(param_name)
        if not is_valid_name:
            logging_error(name_error)
            return False, name_error

        # Validate parameter value
        if not isinstance(param_value, (int, float)):
            error_msg = _("Invalid parameter value type: %s (expected numeric)") % type(param_value).__name__
            logging_error(error_msg)
            return False, error_msg

        master.mav.param_set_send(
            *autopilot_request_target(self.info, master),
            param_name.encode("utf-8"),
            param_value,
            mavlink.MAV_PARAM_TYPE_REAL32,
        )
        # Note: We do NOT update fc_parameters here because:
        # 1. ArduPilot's param_set doesn't send confirmation (no ACK)
        # 2. The parameter should only be updated when read back from FC (via MAVFTP or fetch_param)
        # 3. This ensures fc_parameters always reflects the actual FC state
        return True, ""

    def get_param(self, param_name: str, default: float = nan) -> float:
        """
        Get a parameter value from the local cache.

        Args:
            param_name: The name of the parameter to get
            default: Default value if parameter not found

        Returns:
            float: The parameter value from cache, or default if not found

        """
        return self.fc_parameters.get(param_name, default)

    def fetch_param(self, param_name: str, timeout: int = 5) -> float | None:
        """
        Fetch a parameter from the flight controller using MAVLink PARAM_REQUEST_READ message.

        Args:
            param_name: The name of the parameter to fetch
            timeout: Timeout in seconds to wait for the response. Default is 5

        Returns:
            The parameter value, or None if the controller disconnected or changed.

        """
        master = self.master
        if master is None:
            return None

        # Validate parameter name using ArduPilot standards
        is_valid_name, name_error = validate_param_name(param_name)
        if not is_valid_name:
            logging_error(name_error)
            raise InvalidParamNameError(name_error)

        if timeout <= 0:
            msg = _("Timeout for parameter %s is non-positive, skipping request") % param_name
            logging_error(msg)
            raise ValueError(msg)

        # Send PARAM_REQUEST_READ message
        target = autopilot_request_target(self.info, master)
        master.mav.param_request_read_send(
            *target,
            param_name.encode("utf-8"),
            -1,  # param_index: -1 means use param_id instead
        )

        # Wait for PARAM_VALUE response
        start_time = time_time()
        while time_time() - start_time < timeout:
            param_msg: Any = master.recv_match(type="PARAM_VALUE", blocking=False)
            if not self._is_current(master, target):
                return None
            if param_msg is not None and self._is_from_flight_controller(param_msg, target):
                # Check if this is the parameter we requested
                received_param_name = param_msg.param_id.rstrip("\x00")
                if received_param_name == param_name:
                    logging_debug(_("Received parameter: %s = %s"), param_name, param_msg.param_value)
                    value = float(param_msg.param_value)
                    # Update local cache
                    self.fc_parameters[param_name] = value
                    return value
            if param_msg is None:
                # Sleep only when idle: queued packets from other senders must not delay the FC's answer.
                time_sleep(self.PARAM_FETCH_POLL_DELAY)

        raise TimeoutError(_("Timeout waiting for parameter %s") % param_name)

    def get_nonexistent_parameters(
        self,
        param_names: list[str],
        timeout: float = 2.0,
        *,
        cancellation_requested: Callable[[], bool] | None = None,
    ) -> set[str]:
        """
        Return only parameters explicitly reported absent by the FC.

        A direct PARAM_REQUEST_READ returns PARAM_VALUE for a parameter that
        exists but is hidden from the normal parameter list.  An explicit
        PARAM_ERROR/DOES_NOT_EXIST is the sole result treated as absence;
        timeouts and any other errors deliberately remain inconclusive. Reads
        use batches of ten with one retry, below ArduPilot's twenty-entry queue.
        The timeout applies to each batch. The caller owns exclusive reception.
        Cancellation stops further requests and returns the absences confirmed so far.
        """
        master = self.master
        if master is None:
            return set()
        if timeout <= 0:
            msg = _("Timeout for parameter presence check is non-positive, skipping request")
            logging_error(msg)
            raise ValueError(msg)

        names = sorted(set(param_names))
        for param_name in names:
            is_valid_name, name_error = validate_param_name(param_name)
            if not is_valid_name:
                logging_error(name_error)
                raise InvalidParamNameError(name_error)
        target = autopilot_request_target(self.info, master)

        def cancelled() -> bool:
            return (cancellation_requested is not None and cancellation_requested()) or not self._is_current(master, target)

        nonexistent: set[str] = set()
        for start in range(0, len(names), self.PARAM_PRESENCE_BATCH_SIZE):
            if cancelled():
                break
            nonexistent.update(
                self._probe_parameter_presence_batch(
                    master, names[start : start + self.PARAM_PRESENCE_BATCH_SIZE], timeout, cancelled, target=target
                )
            )
        return nonexistent

    @staticmethod
    def _send_parameter_presence_requests(master: "MavlinkConnection", names: set[str], target: tuple[int, int]) -> None:
        for name in sorted(names):
            master.mav.param_request_read_send(*target, name.encode("ascii"), -1)

    @staticmethod
    def _is_parameter_presence_response(master: "MavlinkConnection", response: Any, target: tuple[int, int]) -> bool:  # noqa: ANN401
        """Accept only the selected controller and errors addressed to this client."""
        if (response.get_srcSystem(), response.get_srcComponent()) != target:
            return False
        if response.get_type() == "PARAM_ERROR":
            return (
                response.target_system in (0, master.source_system)
                and response.target_component in (0, master.source_component)
                and response.param_index == -1
            )
        return True

    def _probe_parameter_presence_batch(
        self,
        master: "MavlinkConnection",
        names: list[str],
        timeout: float,
        cancelled: Callable[[], bool],
        *,
        target: tuple[int, int],
    ) -> set[str]:
        pending = set(names)
        nonexistent: set[str] = set()
        deadline = time_monotonic() + timeout
        retry_at = deadline - timeout / 2
        retried = False
        self._send_parameter_presence_requests(master, pending, target)
        while pending and time_monotonic() < deadline and not cancelled():
            if not retried and time_monotonic() >= retry_at:
                self._send_parameter_presence_requests(master, pending, target)
                retried = True
            # pymavlink 2.4.50 decodes PARAM_ERROR natively, including CRC/signature checks.
            response = master.recv_match(type=["PARAM_VALUE", "PARAM_ERROR"], blocking=False)
            if cancelled():
                break
            if response is None:
                time_sleep(self.PARAM_FETCH_POLL_DELAY)
                continue
            if not self._is_parameter_presence_response(master, response, target):
                continue
            param_name = response.param_id
            if param_name not in pending:
                continue
            pending.remove(param_name)
            if response.get_type() == "PARAM_VALUE":
                self.fc_parameters[param_name] = float(response.param_value)
            elif response.error == self.MAV_PARAM_ERROR_DOES_NOT_EXIST:
                nonexistent.add(param_name)
        return nonexistent

    def clear_parameters(self) -> None:
        """
        Clear all cached parameters.

        This should be called when disconnecting from the flight controller
        to ensure stale parameter data is not retained.
        """
        self.fc_parameters.clear()
        self.download_complete = False
        self._default_system_id = None
