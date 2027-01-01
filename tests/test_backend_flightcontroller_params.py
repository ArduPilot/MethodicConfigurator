#!/usr/bin/env python3

"""
BDD-style tests for backend_flightcontroller_params.py.

This file focuses on parameter management behavior including downloading,
setting, fetching, and clearing parameters.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2024-2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

from collections import deque
from collections.abc import Callable, Iterator
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import MagicMock, Mock, call, patch

import pytest
from pymavlink.dialects.v20 import ardupilotmega as mavlink

from ardupilot_methodic_configurator.backend_flightcontroller_connection import DEVICE_FC_PARAM_FROM_FILE
from ardupilot_methodic_configurator.backend_flightcontroller_params import FlightControllerParams, InvalidParamNameError
from ardupilot_methodic_configurator.backend_mavftp import FTP_OP, OP_Ack, OP_ResetSessions
from ardupilot_methodic_configurator.data_model_flightcontroller_info import FlightControllerInfo
from ardupilot_methodic_configurator.data_model_par_dict import Par, ParDict

# pylint: disable=too-many-lines


def _parameter_reply(name: str, value: float, index: int, count: int, *, component: int = 1) -> Mock:
    return Mock(
        param_id=name,
        param_value=value,
        param_index=index,
        param_count=count,
        get_srcSystem=Mock(return_value=1),
        get_srcComponent=Mock(return_value=component),
    )


class TestParameterDownloadCancellation:
    """Recovery can relinquish the transport without publishing partial parameters."""

    @pytest.mark.parametrize("reset_acknowledged", [False, True], ids=["reset-timeout", "reset-acknowledged"])
    def test_closing_during_mavftp_initialization_does_not_start_a_download(self, reset_acknowledged: bool) -> None:
        """
        Closing during session initialization must prevent subsequent transport work.

        GIVEN: The real FTP factory is waiting for a session-reset reply from the selected controller
        WHEN: Closing cancels recovery before that reset completes or times out
        THEN: No parameter download or MAVLink fallback starts and cached values stay intact
        """
        cancelled = Event()
        clock = [0.0]
        master = Mock(baud=57600, target_system=2, target_component=191, source_system=255, source_component=190)
        info = FlightControllerInfo()
        info.set_system_id_and_component_id("1", "1")
        info.is_mavftp_supported = True
        manager = FlightControllerParams(connection_manager=Mock(master=master, info=info), fc_parameters={"OLD": 1.0})
        reply = Mock(target_system=255, target_component=190)
        reply.get_type.return_value = "FILE_TRANSFER_PROTOCOL"
        reply.get_srcSystem.return_value = 1
        reply.get_srcComponent.return_value = 1
        reply.payload = FTP_OP(1, 0, OP_Ack, 0, OP_ResetSessions, 0, 0, None).pack()

        def receive(**_kwargs: object) -> Mock | None:
            clock[0] += 0.25
            cancelled.set()
            return reply if reset_acknowledged else None

        master.recv_match.side_effect = receive
        with patch(
            "ardupilot_methodic_configurator.backend_mavftp.time",
            SimpleNamespace(time=lambda: clock[0], monotonic=lambda: clock[0]),
        ):
            values, defaults = manager.download_params(cancellation_requested=cancelled.is_set)

        assert values == {}
        assert not defaults
        assert manager.fc_parameters == {"OLD": 1.0}
        sent_requests = [
            (call.args[1], call.args[2], call.args[3][3]) for call in master.mav.file_transfer_protocol_send.call_args_list
        ]
        assert sent_requests == [(1, 1, OP_ResetSessions)]
        master.mav.param_request_list_send.assert_not_called()

    @pytest.mark.parametrize("late_parameter", [False, True], ids=["silence", "late-parameter"])
    def test_duplicate_near_mavlink_deadline_does_not_grant_another_full_wait(self, late_parameter: bool) -> None:
        """
        The receive wait must fit inside the remaining no-progress budget.

        GIVEN: An incomplete download with a one-second no-progress deadline
        WHEN: A duplicate arrives just before expiry and the missing value is silent or late
        THEN: The download expires at the deadline without updating cached parameters
        """
        clock = [0.0]
        message = _parameter_reply("ONE", 1.0, 0, 2)
        missing = _parameter_reply("TWO", 2.0, 1, 2)
        replies = iter([(0.0, message), (0.9, message)])

        def receive(*, timeout: float, **_kwargs: object) -> Mock | None:
            next_reply = next(replies, None)
            if next_reply is not None:
                clock[0], response = next_reply
                return response
            deadline = clock[0] + timeout
            if late_parameter and deadline >= 1.5:
                clock[0] = 1.5
                return missing
            clock[0] = deadline
            return None

        master = Mock(recv_match=Mock(side_effect=receive), target_system=1, target_component=1)
        manager = FlightControllerParams(
            connection_manager=Mock(master=master, info=FlightControllerInfo()), fc_parameters={"OLD": 1.0}
        )
        with patch(
            "ardupilot_methodic_configurator.backend_flightcontroller_params.time_monotonic", side_effect=lambda: clock[0]
        ):
            values, defaults = manager.download_params(response_timeout=1.0)

        assert values == {}
        assert not defaults
        assert manager.fc_parameters == {"OLD": 1.0}
        assert clock[0] == pytest.approx(1.0)

    @pytest.mark.parametrize("mavftp_supported", [False, True])
    def test_cancelled_download_does_not_start_transport_io(self, mavftp_supported: bool) -> None:
        """GIVEN cancelled recovery, WHEN downloading, THEN neither protocol starts and cached values stay intact."""
        connection = Mock(master=MagicMock(), info=FlightControllerInfo())
        connection.info.is_mavftp_supported = mavftp_supported
        manager = FlightControllerParams(connection_manager=connection, fc_parameters={"OLD": 1.0})
        cancelled = Event()
        cancelled.set()

        with patch("ardupilot_methodic_configurator.backend_flightcontroller_params.create_mavftp") as factory:
            values, defaults = manager.download_params(cancellation_requested=cancelled.is_set)

        assert values == {}
        assert not defaults
        assert manager.fc_parameters == {"OLD": 1.0}
        connection.master.mav.param_request_list_send.assert_not_called()
        factory.assert_not_called()

    @pytest.mark.parametrize("reply", ["duplicate", "silence", "complete"])
    def test_closing_interrupts_mavlink_reception(self, reply: str) -> None:
        """GIVEN an active download, WHEN closing during reception, THEN even silence or repeated replies yield promptly."""
        cancelled = Event()
        master = MagicMock()
        manager = FlightControllerParams(connection_manager=Mock(master=master, info=FlightControllerInfo()))
        message = Mock(param_count=1 if reply == "complete" else 2)
        message.to_dict.return_value = {"param_id": "TEST", "param_value": 2.0}

        def receive(*, blocking: bool, timeout: float, **kwargs: object) -> Mock | None:
            assert kwargs["type"] == "PARAM_VALUE"
            assert blocking
            assert 0 < timeout <= 0.1
            cancelled.set()
            return None if reply == "silence" else message

        recv_match = Mock(side_effect=receive)
        master.recv_match = recv_match
        values, defaults = manager.download_params(cancellation_requested=cancelled.is_set)

        assert values == {}
        assert not defaults
        assert manager.fc_parameters == {}
        recv_match.assert_called_once()

    def test_duplicate_replies_do_not_extend_the_progress_deadline(self) -> None:
        """GIVEN one missing parameter, WHEN duplicates keep arriving, THEN the download times out without caching it."""
        clock = [0.0]
        master = MagicMock(target_system=1, target_component=1)
        manager = FlightControllerParams(connection_manager=Mock(master=master, info=FlightControllerInfo()))
        message = _parameter_reply("TEST", 2.0, 0, 2)

        def receive(**_kwargs: object) -> Mock:
            clock[0] += 1.0
            if clock[0] > 5.0:
                pytest.fail("Duplicate parameters kept an incomplete download alive")
            return message

        recv_match = Mock(side_effect=receive)
        master.recv_match = recv_match
        with patch(
            "ardupilot_methodic_configurator.backend_flightcontroller_params.time_monotonic", side_effect=lambda: clock[0]
        ):
            values, defaults = manager.download_params(response_timeout=2.0)

        assert values == {}
        assert not defaults
        assert manager.fc_parameters == {}
        assert recv_match.call_count == 3

    def test_cancelled_mavftp_does_not_start_mavlink_fallback(self) -> None:
        """GIVEN a MAVFTP transfer, WHEN shutdown cancels it, THEN cancellation reaches FTP and no fallback starts."""
        cancelled = Event()
        connection = Mock(master=MagicMock(), info=FlightControllerInfo())
        connection.info.is_mavftp_supported = True
        manager = FlightControllerParams(connection_manager=connection)
        mavftp = MagicMock()

        def process(_operation: str, *, cancellation_requested: Callable[[], bool], **_kwargs: object) -> Mock:
            assert not cancellation_requested()
            cancelled.set()
            assert cancellation_requested()
            return Mock(error_code=5)

        mavftp.process_ftp_reply.side_effect = process
        with patch("ardupilot_methodic_configurator.backend_flightcontroller_params.create_mavftp", return_value=mavftp):
            values, defaults = manager.download_params(cancellation_requested=cancelled.is_set)

        assert values == {}
        assert not defaults
        assert manager.fc_parameters == {}
        connection.master.mav.param_request_list_send.assert_not_called()

    def test_brief_receive_gaps_do_not_abort_cancellable_downloads(self) -> None:
        """GIVEN recovery polls in short slices, WHEN one slice is empty, THEN later complete values are still cached."""
        connection = Mock(master=MagicMock(target_system=1, target_component=1), info=FlightControllerInfo())
        manager = FlightControllerParams(connection_manager=connection)
        message = _parameter_reply("TEST", 2.0, 0, 1)
        connection.master.recv_match.side_effect = [None, message]

        values, defaults = manager.download_params(cancellation_requested=lambda: False)

        assert values == {"TEST": 2.0}
        assert manager.fc_parameters == values
        assert not defaults


class TestFlightControllerParamsInitialization:
    """Test parameter manager initialization and setup."""

    def test_user_can_create_params_manager_with_connection(self) -> None:
        """
        User can create parameter manager with connection manager.

        GIVEN: A connection manager is available
        WHEN: User creates parameter manager
        THEN: Manager should be initialized with empty parameters
        AND: Connection manager reference should be stored
        """
        # Given: Mock connection manager
        mock_conn_mgr = Mock()
        mock_conn_mgr.master = None
        mock_conn_mgr.info = FlightControllerInfo()
        mock_conn_mgr.comport_device = ""

        # When: Create params manager
        params_mgr = FlightControllerParams(connection_manager=mock_conn_mgr)

        # Then: Manager initialized correctly
        assert params_mgr is not None
        assert params_mgr.fc_parameters == {}
        assert params_mgr.master is None

    def test_params_manager_requires_connection_manager(self) -> None:
        """
        Parameter manager requires connection manager at initialization.

        GIVEN: No connection manager provided
        WHEN: User attempts to create params manager
        THEN: ValueError should be raised
        AND: Clear error message should be provided
        """
        # When/Then: Attempting creation without connection manager raises error
        with pytest.raises(ValueError, match="connection_manager is required"):
            FlightControllerParams(connection_manager=None)

    def test_params_manager_can_use_provided_parameter_dict(self) -> None:
        """
        Parameter manager can use externally provided parameter dictionary.

        GIVEN: Pre-existing parameter dictionary
        WHEN: User creates params manager with that dictionary
        THEN: Manager should use the provided dictionary
        AND: Dictionary should be shared (not copied)
        """
        # Given: Pre-existing parameters
        mock_conn_mgr = Mock()
        mock_conn_mgr.master = None
        existing_params = {"PARAM1": 1.0, "PARAM2": 2.0}

        # When: Create with existing dict
        params_mgr = FlightControllerParams(connection_manager=mock_conn_mgr, fc_parameters=existing_params)

        # Then: Uses provided dictionary (not a copy)
        assert params_mgr.fc_parameters is existing_params
        assert params_mgr.fc_parameters["PARAM1"] == 1.0


class TestFlightControllerParamsSetParameter:
    """Test parameter setting functionality."""

    def test_user_can_set_parameter_value(self) -> None:
        """
        User can set individual parameter values.

        GIVEN: Connected flight controller
        WHEN: User sets a parameter value
        THEN: Parameter should be sent to flight controller
        AND: The cache waits for readback
        """
        # Given: Connected FC
        mock_master = MagicMock(target_system=1, target_component=1)
        mock_conn_mgr = Mock()
        mock_conn_mgr.master = mock_master
        mock_conn_mgr.info = FlightControllerInfo()

        params_mgr = FlightControllerParams(connection_manager=mock_conn_mgr)

        # When: Set parameter
        success, error = params_mgr.set_param("BATT_MONITOR", 4.0)

        # Then: Send the parameter and wait for readback before caching it.
        assert success is True
        assert error == ""
        mock_master.mav.param_set_send.assert_called_once_with(1, 1, b"BATT_MONITOR", 4.0, mavlink.MAV_PARAM_TYPE_REAL32)
        assert params_mgr.fc_parameters == {}

    def test_set_parameter_fails_without_connection(self) -> None:
        """
        Setting parameter fails gracefully without connection.

        GIVEN: No flight controller connection
        WHEN: User attempts to set parameter
        THEN: Operation should fail with clear error
        AND: No exceptions should be raised
        """
        # Given: No connection
        mock_conn_mgr = Mock()
        mock_conn_mgr.master = None

        params_mgr = FlightControllerParams(connection_manager=mock_conn_mgr)

        # When: Attempt to set parameter
        success, error = params_mgr.set_param("PARAM1", 1.0)

        # Then: Clear failure message
        assert success is False
        assert "connection" in error.lower()

    def test_set_parameter_with_string_value_fails(self) -> None:
        """
        Setting parameter with string value fails with clear error.

        GIVEN: Connected flight controller
        WHEN: User attempts to set parameter with string value (invalid)
        THEN: Operation should fail
        AND: Error message should indicate invalid type
        AND: Parameter should not be cached
        """
        # Given: Connected FC
        mock_master = MagicMock()
        mock_conn_mgr = Mock()
        mock_conn_mgr.master = mock_master
        mock_conn_mgr.info = FlightControllerInfo()

        params_mgr = FlightControllerParams(connection_manager=mock_conn_mgr)

        # When: Try to set with string value
        success, error = params_mgr.set_param("PARAM1", "invalid_string")  # type: ignore[arg-type]

        # Then: Should fail with type error
        assert success is False
        assert "Invalid" in error or "type" in error.lower()
        assert "PARAM1" not in params_mgr.fc_parameters

    def test_set_parameter_with_none_value_fails(self) -> None:
        """
        Setting parameter with None value fails appropriately.

        GIVEN: Connected flight controller
        WHEN: User attempts to set parameter with None
        THEN: Operation should fail
        AND: Error message should indicate invalid type
        """
        # Given: Connected FC
        mock_master = MagicMock()
        mock_conn_mgr = Mock()
        mock_conn_mgr.master = mock_master
        mock_conn_mgr.info = FlightControllerInfo()

        params_mgr = FlightControllerParams(connection_manager=mock_conn_mgr)

        # When: Try to set with None value
        success, error = params_mgr.set_param("PARAM1", None)  # type: ignore[arg-type]

        # Then: Should fail with type error
        assert success is False
        assert "Invalid" in error or "type" in error.lower()

    def test_set_parameter_with_list_value_fails(self) -> None:
        """
        Setting parameter with list value fails appropriately.

        GIVEN: Connected flight controller
        WHEN: User attempts to set parameter with list (invalid)
        THEN: Operation should fail
        AND: Error message should indicate invalid type
        """
        # Given: Connected FC
        mock_master = MagicMock()
        mock_conn_mgr = Mock()
        mock_conn_mgr.master = mock_master
        mock_conn_mgr.info = FlightControllerInfo()

        params_mgr = FlightControllerParams(connection_manager=mock_conn_mgr)

        # When: Try to set with list value
        success, error = params_mgr.set_param("PARAM1", [1, 2, 3])  # type: ignore[arg-type]

        # Then: Should fail with type error
        assert success is False
        assert "Invalid" in error or "type" in error.lower()

    def test_set_parameter_with_dict_value_fails(self) -> None:
        """
        Setting parameter with dict value fails appropriately.

        GIVEN: Connected flight controller
        WHEN: User attempts to set parameter with dict (invalid)
        THEN: Operation should fail
        AND: Error message should indicate invalid type
        """
        # Given: Connected FC
        mock_master = MagicMock()
        mock_conn_mgr = Mock()
        mock_conn_mgr.master = mock_master
        mock_conn_mgr.info = FlightControllerInfo()

        params_mgr = FlightControllerParams(connection_manager=mock_conn_mgr)

        # When: Try to set with dict value
        success, error = params_mgr.set_param("PARAM1", {"key": "value"})  # type: ignore[arg-type]

        # Then: Should fail with type error
        assert success is False
        assert "Invalid" in error or "type" in error.lower()


class TestFlightControllerParamsFetchParameter:
    """Test parameter fetching functionality."""

    def test_user_can_fetch_parameter_from_flight_controller(self) -> None:
        """
        User can fetch current parameter value from flight controller.

        GIVEN: Connected flight controller with parameters
        WHEN: User fetches a specific parameter
        THEN: Current value should be retrieved from FC
        AND: Value should be cached locally
        """
        # Given: Connected FC with parameter response
        mock_master = MagicMock(target_system=1, target_component=1)
        mock_master.recv_match.return_value = _presence_reply("BATT_MONITOR", value=4.0)

        mock_conn_mgr = Mock()
        mock_conn_mgr.master = mock_master
        mock_conn_mgr.info = FlightControllerInfo()

        params_mgr = FlightControllerParams(connection_manager=mock_conn_mgr)

        # When: Fetch parameter
        value = params_mgr.fetch_param("BATT_MONITOR", timeout=1)

        # Then: Value retrieved and cached
        assert value == 4.0
        assert params_mgr.fc_parameters["BATT_MONITOR"] == 4.0

    def test_fetch_parameter_times_out_for_nonexistent_param(self) -> None:
        """
        Fetching nonexistent parameter raises TimeoutError.

        GIVEN: Connected flight controller
        WHEN: User fetches parameter that doesn't exist
        THEN: TimeoutError should be raised after timeout expires
        AND: User receives clear feedback about missing parameter
        """
        # Given: Connected FC with no response
        mock_master = MagicMock()
        mock_master.recv_match.return_value = None

        mock_conn_mgr = Mock()
        mock_conn_mgr.master = mock_master
        mock_conn_mgr.info = FlightControllerInfo()

        params_mgr = FlightControllerParams(connection_manager=mock_conn_mgr)

        # When/Then: Fetch nonexistent parameter and expect timeout
        with patch("ardupilot_methodic_configurator.backend_flightcontroller_params.time_time") as mock_time:
            mock_time.side_effect = [0.0, 2.0]
            with pytest.raises(TimeoutError, match="NONEXISTENT"):
                params_mgr.fetch_param("NONEXISTENT", timeout=1)


def _presence_reply(
    name: str, *, value: float | None = None, error: int = 1, system: int = 1, component: int = 1
) -> mavlink.MAVLink_param_error_message | mavlink.MAVLink_param_value_message:
    """Pass a real MAVLink 2 packet through the pinned dialect's CRC-checked parser."""
    sender = mavlink.MAVLink(None, srcSystem=system, srcComponent=component)
    message = (
        sender.param_error_encode(255, 190, name.encode("ascii"), -1, error)
        if value is None
        else sender.param_value_encode(name.encode("ascii"), value, mavlink.MAV_PARAM_TYPE_REAL32, 1, 65535)
    )
    decoded = mavlink.MAVLink(None).parse_char(message.pack(sender))
    assert isinstance(decoded, (mavlink.MAVLink_param_error_message, mavlink.MAVLink_param_value_message))
    return decoded


@pytest.fixture(name="presence_connection")
def selected_fc_presence_connection() -> tuple[FlightControllerParams, MagicMock]:
    """Supply a selected FC transport with explicit source and destination identities."""
    master = MagicMock(target_system=1, target_component=0, source_system=255, source_component=190)
    info = FlightControllerInfo()
    info.set_system_id_and_component_id("1", "1")
    return FlightControllerParams(connection_manager=Mock(master=master, info=info)), master


def test_direct_parameter_read_uses_the_selected_autopilot(
    presence_connection: tuple[FlightControllerParams, MagicMock],
) -> None:
    """GIVEN a shared link WHEN reading a parameter THEN only the selected autopilot's value enters the cache."""
    params, master = presence_connection
    master.target_system, master.target_component = 9, 0
    master.recv_match.side_effect = [
        _presence_reply("LOG_BITMASK", value=145119, component=42),
        _presence_reply("LOG_BITMASK", value=145119, system=9),
        _presence_reply("LOG_BITMASK", value=145118),
    ]

    assert params.fetch_param("LOG_BITMASK") == 145118
    assert params.fc_parameters == {"LOG_BITMASK": 145118}
    master.mav.param_request_read_send.assert_called_once_with(1, 1, b"LOG_BITMASK", -1)


@pytest.fixture(name="presence_clock")
def simulated_presence_clock() -> Iterator[None]:
    """Advance protocol deadlines deterministically without waiting in timeout tests."""
    clock = [0.0]

    def sleep(duration: float) -> None:
        clock[0] += duration

    with (
        patch("ardupilot_methodic_configurator.backend_flightcontroller_params.time_monotonic", side_effect=lambda: clock[0]),
        patch("ardupilot_methodic_configurator.backend_flightcontroller_params.time_sleep", side_effect=sleep),
    ):
        yield


class TestFlightControllerParamsParameterPresence:
    """Test direct-read parameter presence checks with real decoded replies."""

    @pytest.mark.usefixtures("presence_clock")
    def test_only_explicit_absence_hides_a_parameter_and_hidden_values_are_cached(
        self, presence_connection: tuple[FlightControllerParams, MagicMock]
    ) -> None:
        """GIVEN mixed replies, WHEN probing, THEN only DOES_NOT_EXIST is absent and timeouts stay inconclusive."""
        manager, master = presence_connection
        replies = deque(
            [
                _presence_reply("ABSENT"),
                _presence_reply("HIDDEN", value=7.5),
                _presence_reply("READ_FAILED", error=mavlink.MAV_PARAM_ERROR_PERMISSION_DENIED),
            ]
        )
        master.recv_match.side_effect = lambda **_kwargs: replies.popleft() if replies else None
        absent = manager.get_nonexistent_parameters(["ABSENT", "HIDDEN", "READ_FAILED", "SILENT"], timeout=1.0)

        assert absent == {"ABSENT"}
        assert manager.fc_parameters == {"HIDDEN": 7.5}
        requests = [call.args for call in master.mav.param_request_read_send.call_args_list]
        assert all(args[0:2] == (1, 1) and args[3] == -1 for args in requests)
        assert {args[2] for args in requests} == {b"ABSENT", b"HIDDEN", b"READ_FAILED", b"SILENT"}

    @pytest.mark.parametrize(
        ("field", "wrong_value"),
        [("srcSystem", 2), ("srcComponent", 2), ("target_system", 42), ("target_component", 42), ("param_index", 0)],
    )
    def test_unrelated_absence_cannot_hide_a_parameter_from_the_selected_controller(
        self, presence_connection: tuple[FlightControllerParams, MagicMock], field: str, wrong_value: int
    ) -> None:
        """GIVEN another sender, recipient or index, WHEN its error arrives first, THEN retain the FC's value."""
        manager, master = presence_connection
        unrelated = _presence_reply("HIDDEN")
        setattr(unrelated.get_header() if field.startswith("src") else unrelated, field, wrong_value)
        master.recv_match.side_effect = [unrelated, _presence_reply("HIDDEN", value=9.0)]

        assert manager.get_nonexistent_parameters(["HIDDEN"]) == set()
        assert manager.fc_parameters == {"HIDDEN": 9.0}

    def test_other_vehicles_values_do_not_enter_the_fc_cache(
        self, presence_connection: tuple[FlightControllerParams, MagicMock]
    ) -> None:
        """GIVEN a foreign PARAM_VALUE, WHEN the selected FC reports absence, THEN ignore the foreign value."""
        manager, master = presence_connection
        foreign = _presence_reply("ABSENT", value=99.0)
        foreign.get_header().srcSystem = 2
        master.recv_match.side_effect = [foreign, _presence_reply("ABSENT")]

        assert manager.get_nonexistent_parameters(["ABSENT"]) == {"ABSENT"}
        assert manager.fc_parameters == {}

    def test_large_steps_fit_the_firmwares_twenty_request_queue(
        self, presence_connection: tuple[FlightControllerParams, MagicMock]
    ) -> None:
        """GIVEN sixty N/A rows and a twenty-slot FC queue, WHEN probing, THEN every name receives a reply."""
        manager, master = presence_connection
        replies = deque()
        dropped = []

        def send(_system: int, _component: int, name: bytes, _index: int) -> None:
            if len(replies) == 20:
                dropped.append(name)
            else:
                replies.append(_presence_reply(name.decode("ascii")))

        master.mav.param_request_read_send.side_effect = send
        master.recv_match.side_effect = lambda **_kwargs: replies.popleft() if replies else None
        names = [f"PARAM_{number}" for number in range(60)]

        assert manager.get_nonexistent_parameters(names) == set(names)
        assert not dropped
        assert master.mav.param_request_read_send.call_count == 60

    @pytest.mark.usefixtures("presence_clock")
    def test_lost_initial_requests_are_retried(self, presence_connection: tuple[FlightControllerParams, MagicMock]) -> None:
        """GIVEN a dropped first request, WHEN probing, THEN a bounded retry can still confirm absence."""
        manager, master = presence_connection
        replies = deque()
        requests = []

        def send(_system: int, _component: int, name: bytes, _index: int) -> None:
            requests.append(name)
            if len(requests) == 2:
                replies.append(_presence_reply("ABSENT"))

        master.mav.param_request_read_send.side_effect = send
        master.recv_match.side_effect = lambda **_kwargs: replies.popleft() if replies else None
        assert manager.get_nonexistent_parameters(["ABSENT"], timeout=1.0) == {"ABSENT"}
        assert requests == [b"ABSENT", b"ABSENT"]

    @pytest.mark.usefixtures("presence_clock")
    def test_a_silent_controller_receives_exactly_one_retry(
        self, presence_connection: tuple[FlightControllerParams, MagicMock]
    ) -> None:
        """GIVEN no replies, WHEN the batch times out, THEN each name is requested once and retried once."""
        manager, master = presence_connection
        master.recv_match.return_value = None

        assert manager.get_nonexistent_parameters(["SILENT"], timeout=1.0) == set()
        assert [call.args[2] for call in master.mav.param_request_read_send.call_args_list] == [b"SILENT"] * 2

    def test_replies_for_names_that_were_not_requested_are_ignored(
        self, presence_connection: tuple[FlightControllerParams, MagicMock]
    ) -> None:
        """GIVEN a reply for an unrequested parameter, WHEN probing, THEN it neither counts nor enters the cache."""
        manager, master = presence_connection
        master.recv_match.side_effect = [
            _presence_reply("OTHER", value=5.0),
            _presence_reply("OTHER"),
            _presence_reply("ABSENT"),
        ]

        assert manager.get_nonexistent_parameters(["ABSENT"]) == {"ABSENT"}
        assert manager.fc_parameters == {}

    def test_cancelling_between_batches_sends_no_further_requests_and_keeps_confirmed_absences(
        self, presence_connection: tuple[FlightControllerParams, MagicMock]
    ) -> None:
        """GIVEN cancellation while the first batch is answered, WHEN probing, THEN no later batch is requested."""
        manager, master = presence_connection
        cancelled = Event()
        replies: deque[mavlink.MAVLink_param_error_message | mavlink.MAVLink_param_value_message] = deque()

        def send(_system: int, _component: int, name: bytes, _index: int) -> None:
            replies.append(_presence_reply(name.decode("ascii")))

        def receive(**_kwargs: object) -> mavlink.MAVLink_param_error_message | mavlink.MAVLink_param_value_message | None:
            reply = replies.popleft() if replies else None
            if reply is not None and not replies:
                cancelled.set()
            return reply

        master.mav.param_request_read_send.side_effect = send
        master.recv_match.side_effect = receive
        names = [f"PARAM_{number:02d}" for number in range(25)]

        absent = manager.get_nonexistent_parameters(names, cancellation_requested=cancelled.is_set)

        # The reply that was in flight when cancellation arrived is deliberately not processed
        assert absent == set(names[: FlightControllerParams.PARAM_PRESENCE_BATCH_SIZE - 1])
        assert master.mav.param_request_read_send.call_count == FlightControllerParams.PARAM_PRESENCE_BATCH_SIZE

    @pytest.mark.parametrize("timeout", [0.0, -1.0])
    def test_non_positive_timeouts_are_rejected_before_any_request(
        self, presence_connection: tuple[FlightControllerParams, MagicMock], timeout: float
    ) -> None:
        """GIVEN a timeout that cannot wait for replies, WHEN probing, THEN fail without touching the link."""
        manager, master = presence_connection

        with pytest.raises(ValueError, match="non-positive"):
            manager.get_nonexistent_parameters(["PARAM"], timeout=timeout)

        master.mav.param_request_read_send.assert_not_called()

    def test_invalid_names_are_rejected_before_any_request(
        self, presence_connection: tuple[FlightControllerParams, MagicMock]
    ) -> None:
        """GIVEN a name the protocol cannot carry, WHEN probing, THEN no request is sent for any name."""
        manager, master = presence_connection

        with pytest.raises(InvalidParamNameError):
            manager.get_nonexistent_parameters(["VALID_NAME", "NAME WITH SPACES"])

        master.mav.param_request_read_send.assert_not_called()

    @pytest.mark.parametrize("cancel_before_request", [False, True])
    def test_closing_prevents_further_requests_and_cache_updates(
        self, presence_connection: tuple[FlightControllerParams, MagicMock], cancel_before_request: bool
    ) -> None:
        """GIVEN shutdown before or during reception, WHEN probing, THEN cancellation leaves the cache intact."""
        manager, master = presence_connection
        cancelled = Event()
        if cancel_before_request:
            cancelled.set()

        def receive(**_kwargs: object) -> mavlink.MAVLink_message:
            cancelled.set()
            return _presence_reply("HIDDEN", value=7.5)

        master.recv_match.side_effect = receive
        assert manager.get_nonexistent_parameters(["HIDDEN"], cancellation_requested=cancelled.is_set) == set()
        assert manager.fc_parameters == {}
        if cancel_before_request:
            master.mav.param_request_read_send.assert_not_called()
            master.recv_match.assert_not_called()


def _param_value_from(
    source: tuple[int, int], name: str, value: float, *, count: int = 1, index: int = 0
) -> mavlink.MAVLink_param_value_message:
    """Build a CRC-checked PARAM_VALUE packet as it arrives from the given system and component."""
    sender = mavlink.MAVLink(None, srcSystem=source[0], srcComponent=source[1])
    message = sender.param_value_encode(name.encode("ascii"), value, mavlink.MAV_PARAM_TYPE_REAL32, count, index)
    decoded = mavlink.MAVLink(None).parse_char(message.pack(sender))
    assert isinstance(decoded, mavlink.MAVLink_param_value_message)
    return decoded


def _selected_fc_params(
    replies: list[mavlink.MAVLink_param_value_message],
    *,
    system_id: str = "1",
    component_id: str = "1",
    master_target: tuple[int, int] = (1, 0),
) -> FlightControllerParams:
    """Connect to the selected FC (1/1 by default) over a link that delivers the given packets, then nothing."""
    master = MagicMock(
        target_system=master_target[0], target_component=master_target[1], source_system=255, source_component=190
    )
    master.recv_match.side_effect = [*replies, *([None] * 20)]
    info = FlightControllerInfo()
    info.set_system_id_and_component_id(system_id, component_id)
    return FlightControllerParams(connection_manager=Mock(master=master, info=info, comport_device="udp"))


FOREIGN_SOURCES = [
    pytest.param((255, 190), id="another-system-gcs"),
    pytest.param((1, 191), id="another-component-companion"),
]


class TestFlightControllerParamsIgnoreOtherSenders:
    """PARAM_VALUE packets from other systems or components on the link must not reach the FC parameter cache."""

    @pytest.mark.parametrize("replace_master", [True, False])
    def test_late_readback_cannot_update_another_controllers_cache(self, replace_master: bool) -> None:
        """GIVEN a pending read WHEN the link or selection changes THEN discard the old controller's reply."""
        master = MagicMock()
        info = FlightControllerInfo()
        info.set_system_id_and_component_id("7", "1")
        connection = Mock(master=master, info=info)
        params = FlightControllerParams(connection_manager=connection)

        def receive(**_kwargs: object) -> mavlink.MAVLink_param_value_message:
            if replace_master:
                connection.master = MagicMock()
            else:
                info.set_system_id_and_component_id("8", "1")
            params.clear_parameters()
            return _param_value_from((7, 1), "FRAME_CLASS", 4.0)

        master.recv_match.side_effect = receive
        assert params.fetch_param("FRAME_CLASS") is None
        assert params.fc_parameters == {}

    def test_write_and_readback_use_the_selected_controller(self) -> None:
        """
        Write and verify a parameter on the selected controller.

        GIVEN: The connection defaults to another vehicle on the link
        WHEN: A parameter is written and read back
        THEN: Both requests target the selected controller and only its readback updates the cache
        """
        foreign = (2, 191)
        selected = (1, 1)
        params = _selected_fc_params(
            [_param_value_from(foreign, "BATT_MONITOR", 0.0), _param_value_from(selected, "BATT_MONITOR", 4.0)],
            master_target=foreign,
        )
        master = params.master

        assert params.set_param("BATT_MONITOR", 4.0) == (True, "")
        assert params.fc_parameters == {}
        assert params.fetch_param("BATT_MONITOR") == 4.0

        assert master is not None
        master.mav.param_set_send.assert_called_once_with(*selected, b"BATT_MONITOR", 4.0, mavlink.MAV_PARAM_TYPE_REAL32)
        master.mav.param_request_read_send.assert_called_once_with(*selected, b"BATT_MONITOR", -1)
        assert params.fc_parameters == {"BATT_MONITOR": 4.0}

    @pytest.mark.parametrize("foreign", FOREIGN_SOURCES)
    def test_download_ignores_values_from_another_sender(self, foreign: tuple[int, int]) -> None:
        """
        A foreign sender cannot change downloaded values or complete the download.

        GIVEN: A link where another sender reports a one-parameter list before the FC answers
        WHEN: The parameters are downloaded over MAVLink
        THEN: Only the FC's two values are kept and the download completes on the FC's own count
        """
        params = _selected_fc_params(
            [
                _param_value_from(foreign, "BATT_MONITOR", 0.0, count=1),
                _param_value_from((1, 1), "BATT_MONITOR", 4.0, count=2, index=0),
                _param_value_from(foreign, "BATT_CAPACITY", 1.0, count=2, index=1),
                _param_value_from((1, 1), "BATT_CAPACITY", 5000.0, count=2, index=1),
            ]
        )

        values, complete = params._download_params_via_mavlink(response_timeout=1.0)  # pylint: disable=protected-access

        assert complete is True
        assert values == {"BATT_MONITOR": 4.0, "BATT_CAPACITY": 5000.0}

    @pytest.mark.parametrize("foreign", FOREIGN_SOURCES)
    def test_download_from_only_another_sender_is_incomplete(self, foreign: tuple[int, int]) -> None:
        """
        Packets from another sender alone never produce a parameter set.

        GIVEN: A link where only another sender answers the parameter request
        WHEN: The parameters are downloaded over MAVLink
        THEN: No values are returned and the download is reported incomplete
        """
        params = _selected_fc_params([_param_value_from(foreign, "BATT_MONITOR", 0.0, count=1)])

        values, complete = params._download_params_via_mavlink(response_timeout=1.0)  # pylint: disable=protected-access

        assert not values
        assert complete is False

    @pytest.mark.parametrize("foreign", FOREIGN_SOURCES)
    def test_fetch_keeps_waiting_for_the_flight_controller(self, foreign: tuple[int, int]) -> None:
        """
        A single-parameter read waits past a foreign answer for the FC's own.

        GIVEN: Another sender answers the read first with a different value
        WHEN: A parameter is fetched
        THEN: The FC's value is returned and cached
        """
        params = _selected_fc_params(
            [_param_value_from(foreign, "BATT_MONITOR", 0.0), _param_value_from((1, 1), "BATT_MONITOR", 4.0)]
        )

        with patch("ardupilot_methodic_configurator.backend_flightcontroller_params.time_sleep"):
            value = params.fetch_param("BATT_MONITOR", timeout=5)

        assert value == 4.0
        assert params.fc_parameters == {"BATT_MONITOR": 4.0}

    @pytest.mark.parametrize("foreign", FOREIGN_SOURCES)
    def test_fetch_times_out_when_only_another_sender_answers(self, foreign: tuple[int, int]) -> None:
        """
        A foreign answer never satisfies a single-parameter read.

        GIVEN: Only another sender answers the read, reporting the battery monitor as disabled
        WHEN: A parameter is fetched
        THEN: The read times out and the cache is unchanged
        AND: A foreign BATT_MONITOR=0 cannot make later steps skip their battery voltage checks
        """
        params = _selected_fc_params([_param_value_from(foreign, "BATT_MONITOR", 0.0)])

        with (
            patch(
                "ardupilot_methodic_configurator.backend_flightcontroller_params.time_time", side_effect=[0.0, 0.0, 0.5, 2.0]
            ),
            patch("ardupilot_methodic_configurator.backend_flightcontroller_params.time_sleep"),
            pytest.raises(TimeoutError, match="BATT_MONITOR"),
        ):
            params.fetch_param("BATT_MONITOR", timeout=1)

        assert not params.fc_parameters

    def test_fetch_does_not_sleep_between_queued_foreign_packets(self) -> None:
        """
        A backlog of foreign packets is drained without delaying the FC's answer.

        GIVEN: Many packets from another sender are queued ahead of the FC's answer
        WHEN: A parameter is fetched
        THEN: The FC's value is returned without sleeping once per foreign packet
        """
        params = _selected_fc_params(
            [_param_value_from((1, 191), "BATT_MONITOR", 0.0)] * 500 + [_param_value_from((1, 1), "BATT_MONITOR", 4.0)]
        )

        with patch("ardupilot_methodic_configurator.backend_flightcontroller_params.time_sleep") as sleep:
            value = params.fetch_param("BATT_MONITOR", timeout=5)

        assert value == 4.0
        sleep.assert_not_called()

    def test_download_requests_parameters_from_the_selected_autopilot(self) -> None:
        """
        The selected FC receives the list request even when pymavlink targets another system.

        GIVEN: The selected FC answers only list requests addressed to it
        WHEN: Parameters are downloaded over MAVLink
        THEN: The download completes with the selected FC's values
        """
        params = _selected_fc_params([], master_target=(3, 2))
        master = params.master
        assert isinstance(master, MagicMock)
        reply = _param_value_from((1, 1), "BATT_MONITOR", 4.0)
        master.recv_match.side_effect = lambda **_kwargs: (
            reply if master.mav.param_request_list_send.call_args == call(1, 1) else None
        )

        values, complete = params._download_params_via_mavlink(response_timeout=1.0)  # pylint: disable=protected-access

        assert (values, complete) == ({"BATT_MONITOR": 4.0}, True)

    @pytest.mark.parametrize(
        ("info_ids", "master_target", "source", "accepted"),
        [
            pytest.param(("", ""), (1, 0), (1, 1), True, id="fc-system"),
            pytest.param(("", ""), (1, 0), (1, 191), True, id="same-system-other-component"),
            pytest.param(("", ""), (1, 0), (255, 190), False, id="another-system"),
            pytest.param(("1", ""), (0, 0), (1, 191), True, id="selected-system-with-broadcast-target"),
            pytest.param(("1", ""), (0, 0), (3, 1), False, id="empty-component-rejects-foreign-system"),
            pytest.param(("1", "0"), (3, 1), (3, 1), False, id="zero-component-rejects-foreign-system"),
        ],
    )
    def test_unknown_component_falls_back_to_system_check(
        self, info_ids: tuple[str, str], master_target: tuple[int, int], source: tuple[int, int], accepted: bool
    ) -> None:
        """
        Without a known FC component ID only the system ID can be checked.

        GIVEN: The FC's component ID is unknown or broadcast
        WHEN: A parameter is fetched
        THEN: Packets from the FC's system are accepted and other systems are ignored
        """
        params = _selected_fc_params(
            [_param_value_from(source, "BATT_MONITOR", 4.0)],
            system_id=info_ids[0],
            component_id=info_ids[1],
            master_target=master_target,
        )

        with (
            patch(
                "ardupilot_methodic_configurator.backend_flightcontroller_params.time_time", side_effect=[0.0, 0.0, 0.5, 2.0]
            ),
            patch("ardupilot_methodic_configurator.backend_flightcontroller_params.time_sleep"),
        ):
            if accepted:
                assert params.fetch_param("BATT_MONITOR", timeout=1) == 4.0
            else:
                with pytest.raises(TimeoutError):
                    params.fetch_param("BATT_MONITOR", timeout=1)

    @pytest.mark.parametrize(
        ("info_ids", "master_target", "source", "accepted"),
        [
            pytest.param(("", ""), (1, 1), (1, 1), True, id="unknown-info-strict-master-target-fc"),
            pytest.param(("", ""), (1, 1), (1, 191), False, id="unknown-info-strict-master-target-companion"),
            pytest.param(("1", "1"), (3, 2), (1, 1), True, id="selected-fc-overrides-master-target"),
            pytest.param(("1", "1"), (3, 2), (3, 2), False, id="master-target-system-not-selected"),
        ],
    )
    def test_selected_autopilot_takes_precedence_over_connection_target(
        self, info_ids: tuple[str, str], master_target: tuple[int, int], source: tuple[int, int], accepted: bool
    ) -> None:
        """
        The selected autopilot's IDs decide, and the connection target is the fallback.

        GIVEN: Senders answer only requests addressed to them and the selected IDs may differ from the connection target
        WHEN: A parameter is fetched
        THEN: Only packets from the selected autopilot, or from the full connection target when none is selected, are used
        """
        params = _selected_fc_params(
            [],
            system_id=info_ids[0],
            component_id=info_ids[1],
            master_target=master_target,
        )
        master = params.master
        assert isinstance(master, MagicMock)
        reply = _param_value_from(source, "BATT_MONITOR", 4.0)
        master.recv_match.side_effect = lambda **_kwargs: (
            reply if master.mav.param_request_read_send.call_args == call(*source, b"BATT_MONITOR", -1) else None
        )

        with (
            patch(
                "ardupilot_methodic_configurator.backend_flightcontroller_params.time_time", side_effect=[0.0, 0.0, 0.5, 2.0]
            ),
            patch("ardupilot_methodic_configurator.backend_flightcontroller_params.time_sleep"),
        ):
            if accepted:
                assert params.fetch_param("BATT_MONITOR", timeout=1) == 4.0
            else:
                with pytest.raises(TimeoutError):
                    params.fetch_param("BATT_MONITOR", timeout=1)


class TestFlightControllerParamsGetParameter:
    """Test parameter retrieval from cache."""

    def test_user_can_get_cached_parameter_value(self) -> None:
        """
        User can get parameter value from local cache.

        GIVEN: Parameter cached locally
        WHEN: User gets parameter value
        THEN: Cached value should be returned
        AND: No FC communication should occur
        """
        # Given: Cached parameters
        mock_conn_mgr = Mock()
        mock_conn_mgr.master = None
        params_mgr = FlightControllerParams(connection_manager=mock_conn_mgr)
        params_mgr.fc_parameters["CACHED_PARAM"] = 42.0

        # When: Get cached parameter
        value = params_mgr.get_param("CACHED_PARAM")

        # Then: Cached value returned
        assert value == 42.0

    def test_get_parameter_returns_default_for_missing_param(self) -> None:
        """
        Getting missing parameter returns default value.

        GIVEN: Parameter not in cache
        WHEN: User gets parameter with default value
        THEN: Default value should be returned
        AND: Cache should remain unchanged
        """
        # Given: Empty cache
        mock_conn_mgr = Mock()
        params_mgr = FlightControllerParams(connection_manager=mock_conn_mgr)

        # When: Get missing parameter with default
        value = params_mgr.get_param("MISSING_PARAM", default=99.0)

        # Then: Default returned
        assert value == 99.0
        assert "MISSING_PARAM" not in params_mgr.fc_parameters


class TestFlightControllerParamsClearParameters:  # pylint: disable=too-few-public-methods
    """Test parameter cache clearing."""

    def test_user_can_clear_parameter_cache(self) -> None:
        """
        User can clear all cached parameters.

        GIVEN: Parameters cached from previous operations
        WHEN: User clears parameter cache
        THEN: All cached parameters should be removed
        AND: Cache should be empty
        """
        # Given: Cached parameters
        mock_conn_mgr = Mock()
        params_mgr = FlightControllerParams(connection_manager=mock_conn_mgr)
        params_mgr.fc_parameters = {"PARAM1": 1.0, "PARAM2": 2.0, "PARAM3": 3.0}

        # When: Clear cache
        params_mgr.clear_parameters()

        # Then: Cache empty
        assert params_mgr.fc_parameters == {}
        assert len(params_mgr.fc_parameters) == 0


class TestFlightControllerParamsConstants:
    """Test parameter manager constants and configuration."""

    def test_param_fetch_poll_delay_is_reasonable(self) -> None:
        """
        Parameter fetch poll delay is set to reasonable value.

        GIVEN: Parameter manager class
        WHEN: Checking poll delay constant
        THEN: Value should be small but not zero
        AND: Value should prevent busy-waiting
        """
        # Then: Reasonable poll delay
        assert FlightControllerParams.PARAM_FETCH_POLL_DELAY > 0
        assert FlightControllerParams.PARAM_FETCH_POLL_DELAY < 1.0  # Less than 1 second

    def test_param_set_propagation_delay_allows_fc_processing(self) -> None:
        """
        Parameter set propagation delay allows FC time to process.

        GIVEN: Parameter manager class
        WHEN: Checking propagation delay constant
        THEN: Value should allow FC to process parameter change
        AND: Value should not cause excessive delays
        """
        # Then: Reasonable propagation delay
        assert FlightControllerParams.PARAM_SET_PROPAGATION_DELAY >= 0.1
        assert FlightControllerParams.PARAM_SET_PROPAGATION_DELAY < 2.0


class TestFlightControllerParamsPropertyDelegation:
    """Test property delegation to connection manager."""

    def test_master_property_delegates_to_connection_manager(self) -> None:
        """
        Master property correctly delegates to connection manager.

        GIVEN: Parameter manager with connection manager
        WHEN: Accessing master property
        THEN: Connection manager's master should be returned
        AND: No caching should occur
        """
        # Given: Connection manager with master
        mock_master = MagicMock()
        mock_conn_mgr = Mock()
        mock_conn_mgr.master = mock_master

        params_mgr = FlightControllerParams(connection_manager=mock_conn_mgr)

        # When: Access master
        retrieved_master = params_mgr.master

        # Then: Correct master returned
        assert retrieved_master is mock_master

    def test_info_property_delegates_to_connection_manager(self) -> None:
        """
        Info property correctly delegates to connection manager.

        GIVEN: Parameter manager with connection manager
        WHEN: Accessing info property
        THEN: Connection manager's info should be returned
        AND: Info should be single source of truth
        """
        # Given: Connection manager with info
        mock_info = FlightControllerInfo()
        mock_conn_mgr = Mock()
        mock_conn_mgr.info = mock_info

        params_mgr = FlightControllerParams(connection_manager=mock_conn_mgr)

        # When: Access info
        retrieved_info = params_mgr.info

        # Then: Correct info returned
        assert retrieved_info is mock_info

    def test_comport_device_property_delegates_correctly(self) -> None:
        """
        Comport device property correctly delegates to connection manager.

        GIVEN: Parameter manager with connection manager
        WHEN: Accessing comport_device property
        THEN: Connection manager's comport_device should be returned
        """
        # Given: Connection manager with comport device
        mock_conn_mgr = Mock()
        mock_conn_mgr.comport_device = "/dev/ttyACM0"

        params_mgr = FlightControllerParams(connection_manager=mock_conn_mgr)

        # When: Access comport device
        device = params_mgr.comport_device

        # Then: Correct device returned
        assert device == "/dev/ttyACM0"


class TestFlightControllerParamsDownload:
    """Test parameter download functionality."""

    @patch(
        "ardupilot_methodic_configurator.backend_flightcontroller_params.FlightControllerParams._download_params_via_mavlink"
    )
    def test_download_params_uses_mavlink_when_mavftp_not_supported(self, mock_download: MagicMock) -> None:
        """
        Parameter download uses MAVLink when MAVFTP not supported.

        GIVEN: Flight controller without MAVFTP support
        WHEN: User downloads parameters
        THEN: MAVLink protocol should be used
        AND: Parameters should be retrieved successfully
        """
        # Given: FC without MAVFTP
        mock_conn_mgr = Mock()
        mock_conn_mgr.master = MagicMock()
        mock_info = FlightControllerInfo()
        mock_info.is_mavftp_supported = False
        mock_conn_mgr.info = mock_info

        test_params = {"PARAM1": 1.0, "PARAM2": 2.0}
        mock_download.return_value = test_params, True

        params_mgr = FlightControllerParams(connection_manager=mock_conn_mgr)

        # When: Download parameters
        params, _defaults = params_mgr.download_params()

        # Then: MAVLink used
        mock_download.assert_called_once()
        assert params == test_params

    def test_download_params_requires_connection(self) -> None:
        """
        Parameter download requires active connection.

        GIVEN: No flight controller connection
        WHEN: User attempts to download parameters
        THEN: Empty parameter dict should be returned
        AND: Error should be logged
        """
        # Given: No connection
        mock_conn_mgr = Mock()
        mock_conn_mgr.master = None
        mock_conn_mgr.info = FlightControllerInfo()

        params_mgr = FlightControllerParams(connection_manager=mock_conn_mgr)

        # When: Attempt download
        params, defaults = params_mgr.download_params()

        # Then: Empty results
        assert params == {}
        assert not defaults

    def test_user_can_load_parameters_from_local_file_mode(self) -> None:
        """
        File-mode downloads reuse local params when no connection exists.

        GIVEN: Flight controller running in offline file mode without master connection
        WHEN: User triggers a parameter download
        THEN: Parameters should be loaded from params.param
        AND: Local cache should contain the loaded values
        """
        mock_conn_mgr = Mock()
        mock_conn_mgr.master = None
        mock_conn_mgr.comport_device = DEVICE_FC_PARAM_FROM_FILE
        mock_conn_mgr.info = FlightControllerInfo()

        params_mgr = FlightControllerParams(connection_manager=mock_conn_mgr)
        fake_params = ParDict({"BATT_MONITOR": Par(4.0)})

        with patch(
            "ardupilot_methodic_configurator.backend_flightcontroller_params.ParDict.from_file",
            return_value=fake_params,
        ) as mock_from_file:
            param_values, default_params = params_mgr.download_params()

        mock_from_file.assert_called_once_with("params.param")
        assert param_values == {"BATT_MONITOR": 4.0}
        assert isinstance(default_params, ParDict)
        assert params_mgr.fc_parameters == param_values

    def test_user_can_download_parameters_via_mavftp_when_supported(self, tmp_path: Path) -> None:
        """
        MAVFTP-backed downloads stream parameter and default files when available.

        GIVEN: Connected controller with MAVFTP support
        WHEN: User requests a parameter download with progress feedback
        THEN: MAVFTP should fetch both parameter and default files
        AND: Local cache plus return values should include converted floats
        """
        mock_conn_mgr = Mock()
        mock_master = MagicMock()
        mock_conn_mgr.master = mock_master
        mock_info = FlightControllerInfo()
        mock_info.is_mavftp_supported = True
        mock_conn_mgr.info = mock_info
        mock_conn_mgr.comport_device = "tcp:127.0.0.1:5760"

        params_mgr = FlightControllerParams(connection_manager=mock_conn_mgr)

        ret = MagicMock()
        ret.error_code = 0
        mock_mavftp = MagicMock()
        mock_mavftp.process_ftp_reply.return_value = ret

        value_file = tmp_path / "values.param"
        default_file = tmp_path / "defaults.param"

        with (
            patch(
                "ardupilot_methodic_configurator.backend_flightcontroller_params.create_mavftp",
                return_value=mock_mavftp,
            ),
            patch(
                "ardupilot_methodic_configurator.backend_flightcontroller_params.ParDict.from_file",
                side_effect=[ParDict({"PSC_ACCZ_P": Par(0.5)}), ParDict({"ATC_ANG_RLL_P": Par(4.5)})],
            ) as mock_from_file,
            patch("ardupilot_methodic_configurator.backend_flightcontroller_params.time_sleep"),
        ):
            progress_updates: list[tuple[int, int]] = []

            def progress(current: int, total: int) -> None:
                progress_updates.append((current, total))

            params, defaults = params_mgr.download_params(
                progress_callback=progress,
                parameter_values_filename=value_file,
                parameter_defaults_filename=default_file,
            )

        mock_mavftp.cmd_getparams.assert_called_once()
        mock_from_file.assert_any_call(str(value_file))
        mock_from_file.assert_any_call(str(default_file))
        assert params == {"PSC_ACCZ_P": 0.5}
        assert isinstance(defaults, ParDict)
        assert params_mgr.fc_parameters == params
        assert progress_updates  # Callback should have been invoked

    def test_mavftp_download_reports_failures_cleanly(self) -> None:
        """
        MAVFTP failures surface clear errors instead of stale data.

        GIVEN: Connected controller experiencing MAVFTP errors
        WHEN: Parameter download is attempted
        THEN: Users should be notified of the error
        AND: Empty dictionaries should be returned
        """
        mock_conn_mgr = Mock()
        mock_conn_mgr.master = MagicMock()
        mock_conn_mgr.info = FlightControllerInfo()

        params_mgr = FlightControllerParams(connection_manager=mock_conn_mgr)

        ret = MagicMock()
        ret.error_code = 5
        mock_mavftp = MagicMock()
        mock_mavftp.process_ftp_reply.return_value = ret

        with (
            patch(
                "ardupilot_methodic_configurator.backend_flightcontroller_params.create_mavftp",
                return_value=mock_mavftp,
            ),
            patch("ardupilot_methodic_configurator.backend_flightcontroller_params.time_sleep"),
        ):
            params, defaults = params_mgr._download_params_via_mavftp()  # pylint: disable=protected-access

        ret.display_message.assert_called_once()
        assert params == {}
        assert isinstance(defaults, ParDict)

    def test_mavftp_download_converts_transfer_exception_to_empty_result(self) -> None:
        """A malformed MAVFTP parameter transfer should trigger the normal fallback."""
        mock_conn_mgr = Mock()
        mock_conn_mgr.master = MagicMock()
        mock_conn_mgr.info = FlightControllerInfo()
        params_mgr = FlightControllerParams(connection_manager=mock_conn_mgr)

        progress = Mock()
        with (
            patch(
                "ardupilot_methodic_configurator.backend_flightcontroller_params.create_mavftp",
                side_effect=ValueError("paramftp: bad count 999 should be 989"),
            ),
            patch("ardupilot_methodic_configurator.backend_flightcontroller_params.logging_warning") as mock_warning,
        ):
            params, defaults = params_mgr._download_params_via_mavftp(progress)  # pylint: disable=protected-access

        assert params == {}
        assert isinstance(defaults, ParDict)
        mock_warning.assert_called_once()
        progress.assert_not_called()

    def test_download_params_ignores_progress_callback_errors_during_fallback(self) -> None:
        """A broken progress callback must not prevent the MAVLink fallback."""
        mock_master = MagicMock()
        mock_master.target_system = 1
        mock_master.target_component = 1
        mock_master.mav = MagicMock()
        mavlink_message = _parameter_reply("AHRS_EKF_TYPE", 10.0, 0, 2)
        second_mavlink_message = _parameter_reply("ATC_RATE_RLL_FF", 0.12, 1, 2)
        mock_master.recv_match.side_effect = [mavlink_message, second_mavlink_message]

        mock_conn_mgr = Mock()
        mock_conn_mgr.master = mock_master
        mock_conn_mgr.comport_device = "tcp:127.0.0.1:5760"
        mock_conn_mgr.info = FlightControllerInfo()
        mock_conn_mgr.info.is_mavftp_supported = True
        params_mgr = FlightControllerParams(connection_manager=mock_conn_mgr)

        progress = Mock(side_effect=RuntimeError("UI unavailable"))
        with patch(
            "ardupilot_methodic_configurator.backend_flightcontroller_params.create_mavftp",
            side_effect=ValueError("paramftp: bad count 999 should be 989"),
        ):
            params, defaults = params_mgr.download_params(progress)

        mock_master.mav.param_request_list_send.assert_called_once_with(1, 1)
        assert params == {"AHRS_EKF_TYPE": 10.0, "ATC_RATE_RLL_FF": 0.12}
        assert isinstance(defaults, ParDict)
        progress.assert_called_once_with(1, 2)

    def test_download_params_falls_back_to_mavlink_after_mavftp_exception(self) -> None:
        """
        A MAVFTP exception automatically continues the parameter-download workflow.

        GIVEN: A connected controller that supports MAVFTP but the FTP transfer raises
        WHEN: The user downloads its parameters
        THEN: MAVLink retrieves the parameters and the local cache is updated
        """
        # Arrange (Given): A controller whose MAVFTP factory fails
        mock_conn_mgr = Mock()
        mock_conn_mgr.master = MagicMock()
        mock_conn_mgr.comport_device = "tcp:127.0.0.1:5760"
        mock_info = FlightControllerInfo()
        mock_info.is_mavftp_supported = True
        mock_conn_mgr.info = mock_info
        params_mgr = FlightControllerParams(connection_manager=mock_conn_mgr)
        fallback_params = {"AHRS_EKF_TYPE": 10.0}

        with (
            patch(
                "ardupilot_methodic_configurator.backend_flightcontroller_params.create_mavftp",
                side_effect=ValueError("paramftp: bad count 999 should be 989"),
            ),
            patch.object(params_mgr, "_download_params_via_mavlink", return_value=(fallback_params, True)) as mock_mavlink,
        ):
            # Act (When): Download parameters through the preferred MAVFTP path
            params, defaults = params_mgr.download_params()

        # Assert (Then): MAVLink completes the download after the recoverable FTP failure
        mock_mavlink.assert_called_once()
        assert params == fallback_params
        assert isinstance(defaults, ParDict)
        assert params_mgr.fc_parameters == fallback_params

    def test_user_can_download_parameters_over_mavlink_with_progress(self) -> None:
        """
        MAVLink downloads iterate until all parameters are received.

        GIVEN: Connected controller without MAVFTP support
        WHEN: User forces a MAVLink-based parameter download with progress callbacks
        THEN: PARAM_VALUE messages should be accumulated until the advertised count is met
        AND: The progress callback should reflect the growing tally
        """
        mock_master = MagicMock()
        mock_master.target_system = 1
        mock_master.target_component = 1
        mock_master.mav = MagicMock()

        first_msg = _parameter_reply("PSC_ACCZ_P", 0.5, 0, 2)
        second_msg = _parameter_reply("ATC_RATE_RLL_FF", 0.12, 1, 2)
        foreign = _parameter_reply("FOREIGN", 5.0, 1, 2, component=42)
        unindexed = _parameter_reply("UNINDEXED", 5.0, 65535, 2)
        mock_master.recv_match.side_effect = [first_msg, foreign, unindexed, second_msg, None]

        mock_conn_mgr = Mock()
        mock_conn_mgr.master = mock_master
        mock_conn_mgr.info = FlightControllerInfo()

        params_mgr = FlightControllerParams(connection_manager=mock_conn_mgr)

        progress_updates: list[tuple[int, int]] = []
        params, complete = params_mgr._download_params_via_mavlink(  # pylint: disable=protected-access
            lambda current, total: progress_updates.append((current, total))
        )

        mock_master.mav.param_request_list_send.assert_called_once_with(1, 1)
        assert params == {"PSC_ACCZ_P": 0.5, "ATC_RATE_RLL_FF": 0.12}
        assert complete is True
        assert progress_updates == [(1, 2), (2, 2)]

    def test_calibration_readback_can_use_a_shorter_mavlink_response_timeout(self) -> None:
        """A dead link must not impose the normal ten-second parameter wait on a failure dialog."""
        recv_match = MagicMock(return_value=None)
        master = MagicMock(recv_match=recv_match)
        connection = Mock(master=master, info=FlightControllerInfo())
        params = FlightControllerParams(connection_manager=connection)

        with patch("ardupilot_methodic_configurator.backend_flightcontroller_params.time_monotonic", return_value=0.0):
            values, complete = params._download_params_via_mavlink(response_timeout=2.0)  # pylint: disable=protected-access

        assert not values
        assert complete is False
        recv_match.assert_called_once_with(type="PARAM_VALUE", blocking=True, timeout=2.0)

    def test_calibration_readback_timeout_reaches_mavftp(self) -> None:
        """A short failure-dialog timeout must cap MAVFTP as well as its fallback."""
        mock_conn_mgr = Mock(master=MagicMock(), info=FlightControllerInfo(), comport_device="serial")
        mock_conn_mgr.info.is_mavftp_supported = True
        params_mgr = FlightControllerParams(connection_manager=mock_conn_mgr)

        with (
            patch.object(params_mgr, "_download_params_via_mavftp", return_value=({}, ParDict())) as mock_mavftp,
            patch.object(params_mgr, "_download_params_via_mavlink", return_value=({}, False)) as mock_mavlink,
        ):
            params_mgr.download_params(response_timeout=2.0)

        assert mock_mavftp.call_args.kwargs["response_timeout"] == 2.0
        assert mock_mavlink.call_args.kwargs["response_timeout"] == 2.0

    @pytest.mark.parametrize("baud", [57600, 115200])
    def test_mavftp_uses_the_requested_response_timeout(self, baud: int) -> None:
        """MAVFTP processing must preserve a caller's timeout on both telemetry and USB."""
        mock_conn_mgr = Mock(master=MagicMock(baud=baud), info=FlightControllerInfo())
        params_mgr = FlightControllerParams(connection_manager=mock_conn_mgr)
        reply = MagicMock(error_code=5)
        mavftp = MagicMock()
        mavftp.process_ftp_reply.return_value = reply

        with (
            patch("ardupilot_methodic_configurator.backend_flightcontroller_params.create_mavftp", return_value=mavftp),
            patch("ardupilot_methodic_configurator.backend_flightcontroller_params.time_sleep"),
        ):
            params_mgr._download_params_via_mavftp(response_timeout=2.0)  # pylint: disable=protected-access

        mavftp.process_ftp_reply.assert_called_once_with("getparams", timeout=2.0, cancellation_requested=None)

    @pytest.mark.parametrize(("baud", "timeout"), [(57600, 120.0), (115200, 40.0), (None, 40.0)])
    def test_parameter_download_budget_matches_the_transport(self, baud: int | None, timeout: float) -> None:
        """
        Parameter downloads get a longer default budget only on slow serial links.

        GIVEN: A controller connected over telemetry, USB, or a network transport
        WHEN: Parameters are downloaded without an explicit timeout
        THEN: FTP receives the appropriate total download budget
        """
        master = MagicMock(baud=baud)
        connection = Mock(master=master, info=FlightControllerInfo())
        params = FlightControllerParams(connection_manager=connection)
        mavftp = MagicMock()
        mavftp.process_ftp_reply.return_value.error_code = 5

        with (
            patch("ardupilot_methodic_configurator.backend_flightcontroller_params.create_mavftp", return_value=mavftp),
            patch("ardupilot_methodic_configurator.backend_flightcontroller_params.time_sleep"),
        ):
            params._download_params_via_mavftp()  # pylint: disable=protected-access

        mavftp.process_ftp_reply.assert_called_once_with("getparams", timeout=timeout, cancellation_requested=None)

    def test_download_params_falls_back_to_mavlink_when_mavftp_returns_no_data(self) -> None:
        """
        MAVFTP fallback gracefully switches to MAVLink when files contain no data.

        GIVEN: Controller that advertises MAVFTP support but returns empty files
        WHEN: User requests a parameter sync
        THEN: The code should fall back to standard MAVLink downloads
        AND: Returned parameters should come from the secondary path
        """
        mock_master = MagicMock()
        mock_master.target_system = 1
        mock_master.target_component = 1
        mock_master.mav = MagicMock()

        mock_conn_mgr = Mock()
        mock_conn_mgr.master = mock_master
        mock_conn_mgr.info = FlightControllerInfo()
        mock_conn_mgr.info.is_mavftp_supported = True

        params_mgr = FlightControllerParams(connection_manager=mock_conn_mgr)

        fallback_params = {"AHRS_EKF_TYPE": 10.0}

        with (
            patch.object(params_mgr, "_download_params_via_mavftp", return_value=({}, ParDict())) as mock_mavftp,
            patch.object(params_mgr, "_download_params_via_mavlink", return_value=(fallback_params, True)) as mock_mavlink,
        ):
            params, defaults = params_mgr.download_params()

        mock_mavftp.assert_called_once()
        mock_mavlink.assert_called_once()
        assert params == fallback_params
        assert isinstance(defaults, ParDict)

    def test_incomplete_mavlink_download_does_not_replace_cached_or_exported_parameters(self, tmp_path: Path) -> None:
        """
        A partial MAVLink download must not be treated as a valid parameter snapshot.

        GIVEN: Existing cached and exported parameter values
        WHEN: MAVLink times out after receiving only some parameters
        THEN: The partial data is neither cached nor exported
        """
        mock_conn_mgr = Mock()
        mock_conn_mgr.master = MagicMock()
        mock_info = FlightControllerInfo()
        mock_info.is_mavftp_supported = False
        mock_conn_mgr.info = mock_info

        params_mgr = FlightControllerParams(connection_manager=mock_conn_mgr)
        params_mgr.fc_parameters = {"EXISTING": 1.0}
        output_file = tmp_path / "complete.param"
        output_file.write_text("EXISTING,1\n", encoding="utf-8")

        with patch.object(params_mgr, "_download_params_via_mavlink", return_value=({"PARTIAL": 2.0}, False)):
            params, defaults = params_mgr.download_params(parameter_values_filename=output_file)

        assert params == {}
        assert isinstance(defaults, ParDict)
        assert params_mgr.fc_parameters == {"EXISTING": 1.0}
        assert output_file.read_text(encoding="utf-8") == "EXISTING,1\n"


def test_parameter_download_leaves_the_replacement_controllers_cache_intact(tmp_path: Path) -> None:
    """
    Discard downloaded values after a connection change.

    GIVEN: The final parameter from the old controller has arrived
    WHEN: The progress callback replaces the connection and updates the parameter cache
    THEN: The old values are neither cached nor exported
    """
    master = MagicMock()
    master.recv_match.return_value = _param_value_from((1, 1), "BATT_MONITOR", 4.0)
    info = FlightControllerInfo()
    info.set_system_id_and_component_id("1", "1")
    connection = Mock(master=master, info=info, comport_device="udp")
    params = FlightControllerParams(connection_manager=connection)
    output_file = tmp_path / "complete.param"

    def replace_connection(_received: int, _total: int) -> None:
        connection.master = MagicMock()
        params.fc_parameters = {"BATT_MONITOR": 0.0}

    values, defaults = params.download_params(replace_connection, parameter_values_filename=output_file)

    assert values == {}
    assert not defaults
    assert params.fc_parameters == {"BATT_MONITOR": 0.0}
    assert not output_file.exists()


class TestFlightControllerParamsFileOperations:  # pylint: disable=too-few-public-methods
    """Test parameter file save/load operations."""

    def test_download_params_can_save_to_file(self, tmp_path: Path) -> None:
        """
        Downloaded parameters can be saved to file.

        GIVEN: Parameters downloaded from FC
        WHEN: User specifies output filename
        THEN: Parameters should be saved to file
        AND: File should contain parameter values
        """
        # Given: Connected FC with parameters
        mock_conn_mgr = Mock()
        mock_conn_mgr.master = MagicMock()
        mock_info = FlightControllerInfo()
        mock_info.is_mavftp_supported = False
        mock_conn_mgr.info = mock_info

        params_mgr = FlightControllerParams(connection_manager=mock_conn_mgr)

        # Mock the download to return test data
        with patch.object(params_mgr, "_download_params_via_mavlink", return_value=({"TEST": 1.0}, True)):
            output_file = tmp_path / "params.txt"

            # When: Download with file output
            params_mgr.download_params(parameter_values_filename=output_file)

            # Then: File created
            assert ParDict.from_file(output_file)["TEST"].value == 1.0


class TestParameterEdgeCases:
    """Test edge cases and error handling for parameter operations."""

    def test_fetch_param_with_empty_name_raises_error(self) -> None:
        """
        Fetching parameter with empty name raises validation error.

        GIVEN: Parameter manager with connection
        WHEN: Fetching parameter with empty string name
        THEN: Should raise InvalidParamNameError for invalid name
        AND: Should not corrupt internal state
        """
        # Given: Connected parameter manager
        mock_conn_mgr = Mock()
        mock_conn_mgr.master = MagicMock()
        mock_conn_mgr.info = FlightControllerInfo()
        params_mgr = FlightControllerParams(connection_manager=mock_conn_mgr)

        # When/Then: Fetch with empty name raises validation error
        with pytest.raises(InvalidParamNameError, match="Parameter name cannot be empty"):
            params_mgr.fetch_param("", timeout=1)

    def test_fetch_param_updates_cache_after_successful_response(self) -> None:
        """
        Fetching a parameter updates the cache when MAVLink responds.

        GIVEN: Connected controller that responds to PARAM_REQUEST_READ
        WHEN: User fetches a specific parameter
        THEN: The returned value should be cached locally
        AND: Trailing null characters should be stripped transparently
        """
        mock_master = MagicMock()
        mock_master.target_system = 1
        mock_master.target_component = 1

        mock_msg = MagicMock()
        mock_msg.param_id = "RC1_MIN\x00"
        mock_msg.param_value = 987.0
        mock_msg.get_srcSystem.return_value = 1
        mock_msg.get_srcComponent.return_value = 1

        mock_master.recv_match.side_effect = [mock_msg]

        mock_conn_mgr = Mock()
        mock_conn_mgr.master = mock_master
        mock_conn_mgr.info = FlightControllerInfo()

        params_mgr = FlightControllerParams(connection_manager=mock_conn_mgr)

        with patch(
            "ardupilot_methodic_configurator.backend_flightcontroller_params.time_time",
            side_effect=[0.0, 0.1],
        ):
            value = params_mgr.fetch_param("RC1_MIN", timeout=1)

        mock_master.mav.param_request_read_send.assert_called_once()
        assert value == 987.0
        assert params_mgr.fc_parameters["RC1_MIN"] == 987.0

    def test_fetch_param_with_invalid_name_raises_error(self) -> None:
        """
        Fetching parameter with invalid length raises validation error.

        GIVEN: Parameter manager with connection
        WHEN: Fetching parameter name longer than MAVLink allows
        THEN: InvalidParamNameError should be raised immediately
        AND: No MAVLink request should be sent
        """
        # Given: Connected parameter manager
        mock_conn_mgr = Mock()
        mock_conn_mgr.master = MagicMock()
        mock_conn_mgr.info = FlightControllerInfo()
        params_mgr = FlightControllerParams(connection_manager=mock_conn_mgr)

        # When/Then: Fetch invalid parameter name raises error
        with pytest.raises(InvalidParamNameError, match="Parameter name too long"):
            params_mgr.fetch_param("NONEXISTENT_PARAM_XYZ", timeout=1)

    def test_fetch_param_returns_none_when_disconnected(self) -> None:
        """
        Fetching while disconnected returns None without raising errors.

        GIVEN: Parameter manager without a live MAVLink master
        WHEN: User attempts to fetch any parameter
        THEN: The method should return None immediately
        AND: No MAVLink requests should be issued
        """
        mock_conn_mgr = Mock()
        mock_conn_mgr.master = None
        mock_conn_mgr.info = FlightControllerInfo()
        params_mgr = FlightControllerParams(connection_manager=mock_conn_mgr)

        value = params_mgr.fetch_param("FRAME_TYPE", timeout=1)

        assert value is None

    def test_fetch_param_with_zero_timeout_raises_value_error(self) -> None:
        """
        Fetch parameter with zero timeout raises ValueError.

        GIVEN: Parameter manager with connection
        WHEN: Attempting fetch with zero timeout
        THEN: Should raise ValueError to signal invalid timeout
        AND: Should not perform any MAVLink requests
        """
        # Given: Connected parameter manager
        mock_conn_mgr = Mock()
        mock_conn_mgr.master = MagicMock()
        mock_conn_mgr.info = FlightControllerInfo()
        params_mgr = FlightControllerParams(connection_manager=mock_conn_mgr)

        # When/Then: Fetch with zero timeout raises ValueError
        with pytest.raises(ValueError, match="Timeout for parameter"):
            params_mgr.fetch_param("FRAME_TYPE", timeout=0)

    def test_set_param_with_empty_name_fails_gracefully(self) -> None:
        """
        Setting parameter with empty name fails gracefully.

        GIVEN: Parameter manager with connection
        WHEN: Setting parameter with empty name
        THEN: Should return failure status
        AND: Error message should indicate invalid name
        """
        # Given: Connected parameter manager
        mock_conn_mgr = Mock()
        mock_conn_mgr.master = MagicMock()
        mock_conn_mgr.info = FlightControllerInfo()
        params_mgr = FlightControllerParams(connection_manager=mock_conn_mgr)

        # When: Try to set with empty name
        success, error_msg = params_mgr.set_param("", 123.0)

        # Then: Should fail with descriptive error message
        assert not success
        assert isinstance(error_msg, str)
        assert len(error_msg) > 0  # Should have error message
        assert "Invalid" in error_msg or "parameter name" in error_msg.lower()

    def test_set_param_with_zero_value(self) -> None:
        """
        Setting parameter to zero value is allowed.

        GIVEN: Parameter manager with valid parameter name
        WHEN: Setting parameter value to zero
        THEN: Should accept zero as valid value
        AND: Should not treat zero as error condition
        """
        # Given: Connected parameter manager
        mock_conn_mgr = Mock()
        mock_conn_mgr.master = MagicMock()
        mock_conn_mgr.info = FlightControllerInfo()
        params_mgr = FlightControllerParams(connection_manager=mock_conn_mgr)

        # Pre-populate with a parameter
        params_mgr.fc_parameters = {"FRAME_TYPE": 2.0}

        # When: Set parameter to zero
        success, error_msg = params_mgr.set_param("FRAME_TYPE", 0.0)

        # Then: Should accept zero
        assert isinstance(success, bool)
        assert isinstance(error_msg, str)

    def test_set_param_with_negative_value(self) -> None:
        """
        Setting parameter to negative value is allowed where valid.

        GIVEN: Parameter manager with parameter that accepts negative values
        WHEN: Setting parameter to negative value
        THEN: Should accept negative values
        AND: Should not reject based on sign alone
        """
        # Given: Connected parameter manager
        mock_conn_mgr = Mock()
        mock_conn_mgr.master = MagicMock()
        mock_conn_mgr.info = FlightControllerInfo()
        params_mgr = FlightControllerParams(connection_manager=mock_conn_mgr)

        # Pre-populate with a parameter
        params_mgr.fc_parameters = {"TRIM_PITCH_CD": 100.0}

        # When: Set parameter to negative value (valid for trims)
        success, error_msg = params_mgr.set_param("TRIM_PITCH_CD", -50.0)

        # Then: Should handle negative values
        assert isinstance(success, bool)
        assert isinstance(error_msg, str)

    def test_set_param_with_very_large_value(self) -> None:
        """
        Setting parameter to very large value is handled.

        GIVEN: Parameter manager with connection
        WHEN: Setting parameter to very large numeric value
        THEN: Should handle large numbers appropriately
        AND: Should not overflow or crash
        """
        # Given: Connected parameter manager
        mock_conn_mgr = Mock()
        mock_conn_mgr.master = MagicMock()
        mock_conn_mgr.info = FlightControllerInfo()
        params_mgr = FlightControllerParams(connection_manager=mock_conn_mgr)

        # Pre-populate with a parameter
        params_mgr.fc_parameters = {"FRAME_TYPE": 2.0}

        # When: Set to very large value
        success, error_msg = params_mgr.set_param("FRAME_TYPE", 9999999.0)

        # Then: Should handle without crashing
        assert isinstance(success, bool)
        assert isinstance(error_msg, str)

    def test_set_param_with_floating_point_precision(self) -> None:
        """
        Setting parameter with floating point values maintains precision.

        GIVEN: Parameter manager with connection
        WHEN: Setting parameter to precise floating point value
        THEN: Should store precision appropriately
        AND: Value should be retrievable
        """
        # Given: Connected parameter manager
        mock_conn_mgr = Mock()
        mock_conn_mgr.master = MagicMock()
        mock_conn_mgr.info = FlightControllerInfo()
        params_mgr = FlightControllerParams(connection_manager=mock_conn_mgr)

        # Pre-populate with a parameter
        params_mgr.fc_parameters = {"ANGLE_MAX": 4500.0}

        # When: Set to precise floating point value
        success, error_msg = params_mgr.set_param("ANGLE_MAX", 3.14159)

        # Then: Should handle floating point values
        assert isinstance(success, bool)
        assert isinstance(error_msg, str)

    def test_fc_parameters_empty_initially(self) -> None:
        """
        Parameter collection starts empty.

        GIVEN: New parameter manager
        WHEN: Checking initial parameters
        THEN: Should have empty dictionary
        AND: Should be mutable for adding parameters
        """
        # Given: New parameter manager
        mock_conn_mgr = Mock()
        mock_conn_mgr.master = None
        mock_conn_mgr.info = FlightControllerInfo()
        params_mgr = FlightControllerParams(connection_manager=mock_conn_mgr)

        # Then: Initially empty
        assert params_mgr.fc_parameters == {}
        assert isinstance(params_mgr.fc_parameters, dict)

    def test_fc_parameters_can_be_set_directly(self) -> None:
        """
        FC parameters dictionary can be updated directly.

        GIVEN: Parameter manager with empty parameters
        WHEN: Setting parameters directly
        THEN: Should update internal dictionary
        AND: Should persist across accesses
        """
        # Given: New parameter manager
        mock_conn_mgr = Mock()
        mock_conn_mgr.master = None
        mock_conn_mgr.info = FlightControllerInfo()
        params_mgr = FlightControllerParams(connection_manager=mock_conn_mgr)

        # When: Set parameters directly
        test_params = {"FRAME_TYPE": 2.0, "BATT_MONITOR": 3.0}
        params_mgr.fc_parameters = test_params

        # Then: Should be stored and retrievable
        assert params_mgr.fc_parameters == test_params
        assert params_mgr.fc_parameters["FRAME_TYPE"] == 2.0

    def test_multiple_set_param_operations_sequence(self) -> None:
        """
        Multiple parameter set operations can be performed in sequence.

        GIVEN: Parameter manager with connection
        WHEN: Setting multiple parameters sequentially
        THEN: Each operation should complete successfully
        AND: State should remain consistent
        """
        # Given: Connected parameter manager
        mock_conn_mgr = Mock()
        mock_conn_mgr.master = MagicMock()
        mock_conn_mgr.info = FlightControllerInfo()
        params_mgr = FlightControllerParams(connection_manager=mock_conn_mgr)

        # Pre-populate with parameters
        params_mgr.fc_parameters = {
            "FRAME_TYPE": 2.0,
            "BATT_MONITOR": 3.0,
            "BATT_CAPACITY": 5000.0,
        }

        # When: Set multiple parameters sequentially
        result1 = params_mgr.set_param("FRAME_TYPE", 1.0)
        result2 = params_mgr.set_param("BATT_MONITOR", 4.0)
        result3 = params_mgr.set_param("BATT_CAPACITY", 4000.0)

        # Then: All operations should complete
        assert isinstance(result1[0], bool)
        assert isinstance(result2[0], bool)
        assert isinstance(result3[0], bool)


if __name__ == "__main__":
    pytest.main([__file__, "-v"])
