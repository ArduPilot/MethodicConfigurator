#!/usr/bin/env python3

"""
Unit tests for backend_flightcontroller_commands.py.

These tests target specific implementation branches and internal code paths for
coverage purposes. For behavior-driven tests of flight controller command functionality,
see test_backend_flightcontroller_commands.py.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2024-2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

from collections.abc import Callable
from unittest.mock import MagicMock, Mock, patch

import pytest
from pymavlink import mavutil

from ardupilot_methodic_configurator.backend_flightcontroller_commands import FlightControllerCommands

# pylint: disable=protected-access


class TestSendCommandAndWaitAckBranches:
    """Unit tests for the internal branch logic of send_command_and_wait_ack."""

    def test_in_progress_ack_with_zero_progress_does_not_log_percentage(self) -> None:
        """
        Branch: MAV_RESULT_IN_PROGRESS with progress=0 skips the debug log call.

        The source code contains:
            if msg.progress is not None and msg.progress > 0:
                logging_debug(...)

        This test exercises the else path (progress <= 0) and verifies that
        logging_debug is not called with the percentage format string, then
        confirms the command eventually times out.
        """
        mock_master = MagicMock()
        mock_master.target_system = 1
        mock_master.target_component = 1

        mock_ack = MagicMock()
        mock_ack.command = 999
        mock_ack.result = mavutil.mavlink.MAV_RESULT_IN_PROGRESS
        mock_ack.progress = 0  # <= 0 means logging_debug is NOT called for percentage

        call_count = [0]

        def side_effect_recv_match(*_args, **_kwargs) -> object:
            call_count[0] += 1
            if call_count[0] <= 2:
                return mock_ack
            return None  # Stop returning ACK so the loop times out

        mock_master.recv_match.side_effect = side_effect_recv_match

        mock_conn_mgr = Mock()
        mock_conn_mgr.master = mock_master

        commands_mgr = FlightControllerCommands(params_manager=Mock(), connection_manager=mock_conn_mgr)

        with patch("ardupilot_methodic_configurator.backend_flightcontroller_commands.logging_debug") as mock_debug:
            success, error = commands_mgr.send_command_and_wait_ack(command=999, timeout=0.3)

        assert success is False
        assert "timeout" in error.lower()
        # logging_debug should NOT have been called with the progress format string
        progress_log_calls = [c for c in mock_debug.call_args_list if c.args and "progress" in str(c.args[0]).lower()]
        assert progress_log_calls == [], "logging_debug should not have logged progress when progress=0"

    def test_in_progress_ack_with_positive_progress_logs_percentage(self) -> None:
        """
        Branch: MAV_RESULT_IN_PROGRESS with progress>0 triggers the debug log call.

        Exercises the complementary path to the test above: when progress is
        positive, logging_debug IS called with the percentage format string.
        After logging, the loop continues and eventually times out.
        """
        mock_master = MagicMock()
        mock_master.target_system = 1
        mock_master.target_component = 1

        mock_ack = MagicMock()
        mock_ack.command = 888
        mock_ack.result = mavutil.mavlink.MAV_RESULT_IN_PROGRESS
        mock_ack.progress = 50  # > 0 → should trigger the debug log

        call_count = [0]

        def side_effect_recv_match(*_args, **_kwargs) -> object:
            call_count[0] += 1
            if call_count[0] <= 1:
                return mock_ack
            return None  # Time out after one in-progress message

        mock_master.recv_match.side_effect = side_effect_recv_match

        mock_conn_mgr = Mock()
        mock_conn_mgr.master = mock_master

        commands_mgr = FlightControllerCommands(params_manager=Mock(), connection_manager=mock_conn_mgr)

        with patch("ardupilot_methodic_configurator.backend_flightcontroller_commands.logging_debug") as mock_debug:
            success, _ = commands_mgr.send_command_and_wait_ack(command=888, timeout=0.3)

        assert success is False  # Timed out
        mock_debug.assert_any_call("Command in progress: %(progress)d%%", {"progress": 50})
        # logging_debug SHOULD have been called with a progress-related message
        progress_log_calls = [c for c in mock_debug.call_args_list if c.args and "progress" in str(c.args[0]).lower()]
        assert progress_log_calls != [], "logging_debug should have logged progress when progress=50"

    @pytest.mark.parametrize(
        ("result_code", "expected_keyword"),
        [
            (mavutil.mavlink.MAV_RESULT_TEMPORARILY_REJECTED, "rejected"),
            (mavutil.mavlink.MAV_RESULT_DENIED, "denied"),
            (mavutil.mavlink.MAV_RESULT_UNSUPPORTED, "unsupported"),
            (mavutil.mavlink.MAV_RESULT_FAILED, "failed"),
        ],
    )
    def test_known_failure_result_codes_map_to_correct_error_messages(self, result_code: int, expected_keyword: str) -> None:
        """
        Branch: each known non-ACCEPTED result code maps to a specific error string.

        Exercises the result_messages dict lookup for every non-success, non-progress
        result code defined by the protocol.
        """
        mock_master = MagicMock()
        mock_master.target_system = 1
        mock_master.target_component = 1

        mock_ack = MagicMock()
        mock_ack.command = 777
        mock_ack.result = result_code
        mock_master.recv_match.return_value = mock_ack

        mock_conn_mgr = Mock()
        mock_conn_mgr.master = mock_master

        commands_mgr = FlightControllerCommands(params_manager=Mock(), connection_manager=mock_conn_mgr)

        success, error = commands_mgr.send_command_and_wait_ack(command=777, timeout=1.0)

        assert success is False
        assert expected_keyword in error.lower(), f"Expected '{expected_keyword}' in error: {error!r}"


class TestFlightControllerCommandsMissingConnectionBranches:
    """Branch tests for commands when master is None (no active connection)."""

    @pytest.fixture
    def disconnected_commands_mgr(self) -> FlightControllerCommands:
        """Provide a FlightControllerCommands instance with no active connection."""
        mock_conn_mgr = Mock()
        mock_conn_mgr.master = None
        return FlightControllerCommands(params_manager=Mock(), connection_manager=mock_conn_mgr)

    def test_send_command_and_wait_ack_fails_without_connection(
        self, disconnected_commands_mgr: FlightControllerCommands
    ) -> None:
        """
        send_command_and_wait_ack returns (False, error) when master is None.

        GIVEN: No flight controller connection (master is None)
        WHEN: send_command_and_wait_ack is called
        THEN: False should be returned with an error mentioning the missing connection
        AND: No exceptions should be raised
        """
        success, error = disconnected_commands_mgr.send_command_and_wait_ack(command=999, timeout=0.5)

        assert success is False
        assert error != ""
        assert "connection" in error.lower()

    def test_stop_all_motors_fails_without_connection(self, disconnected_commands_mgr: FlightControllerCommands) -> None:
        """
        stop_all_motors returns (False, error) when master is None.

        GIVEN: No flight controller connection
        WHEN: stop_all_motors is called
        THEN: False should be returned with an error mentioning the missing connection
        AND: No exceptions should be raised
        """
        success, error = disconnected_commands_mgr.stop_all_motors()

        assert success is False
        assert error != ""
        assert "connection" in error.lower()

    def test_request_periodic_battery_status_fails_without_connection(
        self, disconnected_commands_mgr: FlightControllerCommands
    ) -> None:
        """
        request_periodic_battery_status returns (False, error) when master is None.

        GIVEN: No flight controller connection
        WHEN: request_periodic_battery_status is called
        THEN: False should be returned with an error mentioning the missing connection
        AND: No exceptions should be raised
        """
        success, error = disconnected_commands_mgr.request_periodic_battery_status()

        assert success is False
        assert error != ""
        assert "connection" in error.lower()


class TestFlightControllerCommandsFailureBranches:
    """Branch tests for failure result codes returned by the flight controller."""

    @pytest.fixture
    def commands_mgr_motor_ack(self) -> Callable[[int], FlightControllerCommands]:
        """Factory fixture: returns a callable that builds a commands manager with a given MAV_CMD_DO_MOTOR_TEST ACK."""

        def _make(result_code: int) -> FlightControllerCommands:
            mock_master = MagicMock()
            mock_master.target_system = 1
            mock_master.target_component = 1

            mock_ack = MagicMock()
            mock_ack.command = mavutil.mavlink.MAV_CMD_DO_MOTOR_TEST
            mock_ack.get_srcSystem.return_value = mock_master.target_system
            mock_ack.get_srcComponent.return_value = mock_master.target_component
            mock_ack.result = result_code

            mock_master.recv_match.return_value = mock_ack
            mock_conn_mgr = Mock()
            mock_conn_mgr.master = mock_master
            mock_params_mgr = Mock()
            mock_params_mgr.fc_parameters = {}

            return FlightControllerCommands(params_manager=mock_params_mgr, connection_manager=mock_conn_mgr)

        return _make  # type: ignore[return-value]

    def test_reset_all_parameters_handles_command_failure(self, mock_connected_master: tuple[MagicMock, Mock]) -> None:
        """
        reset_all_parameters_to_default returns (False, error) when the FC denies the command.

        GIVEN: Connected flight controller that denies the parameter reset command
        WHEN: reset_all_parameters_to_default is called
        THEN: False should be returned with "denied" in the error message
        AND: fc_parameters should NOT be cleared on failure
        """
        mock_master, mock_conn_mgr = mock_connected_master

        mock_ack = MagicMock()
        mock_ack.command = mavutil.mavlink.MAV_CMD_PREFLIGHT_STORAGE
        mock_ack.get_srcSystem.return_value = mock_master.target_system
        mock_ack.get_srcComponent.return_value = mock_master.target_component
        mock_ack.result = mavutil.mavlink.MAV_RESULT_DENIED
        mock_master.recv_match.return_value = mock_ack

        mock_params_mgr = Mock()
        mock_params_mgr.fc_parameters = {"PARAM1": 1.0}

        commands_mgr = FlightControllerCommands(params_manager=mock_params_mgr, connection_manager=mock_conn_mgr)

        success, error = commands_mgr.reset_all_parameters_to_default()

        assert success is False
        assert "denied" in error.lower()
        assert len(mock_params_mgr.fc_parameters) > 0, "fc_parameters must NOT be cleared on failure"

    def test_test_motors_in_sequence_handles_command_failure(
        self, commands_mgr_motor_ack: Callable[[int], FlightControllerCommands]
    ) -> None:
        """
        test_motors_in_sequence returns (False, error) when the FC reports FAILED.

        GIVEN: Connected flight controller that rejects the sequential motor test command
        WHEN: test_motors_in_sequence is called
        THEN: False should be returned with "failed" in the error message
        """
        commands_mgr = commands_mgr_motor_ack(mavutil.mavlink.MAV_RESULT_FAILED)

        success, error = commands_mgr.test_motors_in_sequence(
            start_motor=1, motor_count=4, throttle_percent=10, timeout_seconds=2
        )

        assert success is False
        assert error != ""
        assert "failed" in error.lower()

    def test_stop_all_motors_handles_command_failure(
        self, commands_mgr_motor_ack: Callable[[int], FlightControllerCommands]
    ) -> None:
        """
        stop_all_motors returns (False, error) when the FC reports UNSUPPORTED.

        GIVEN: Connected flight controller that reports the motor stop command as unsupported
        WHEN: stop_all_motors is called
        THEN: False should be returned with "unsupported" in the error message
        """
        commands_mgr = commands_mgr_motor_ack(mavutil.mavlink.MAV_RESULT_UNSUPPORTED)

        success, error = commands_mgr.stop_all_motors()

        assert success is False
        assert error != ""
        assert "unsupported" in error.lower()


class TestCompassCalibrationProgressPolling:
    """Tests for compass calibration MAVLink polling behavior."""

    def test_start_compass_calibration_returns_clear_error_when_disconnected(self) -> None:
        """
        The backend rejects compass calibration when no FC connection exists.

        GIVEN: The flight controller connection is unavailable
        WHEN: start_compass_calibration is called
        THEN: The command is not sent
        AND: A clear connection error is returned
        """
        mock_conn_mgr = Mock()
        mock_conn_mgr.master = None
        commands_mgr = FlightControllerCommands(params_manager=Mock(), connection_manager=mock_conn_mgr)

        success, error = commands_mgr.start_compass_calibration()

        assert success is False
        assert "No flight controller connection available" in error

    def test_start_compass_calibration_sends_expected_mavlink_command(self, caplog: pytest.LogCaptureFixture) -> None:
        """
        The backend sends the compass calibration start command with the expected parameters.

        GIVEN: The flight controller is connected
        WHEN: start_compass_calibration is called
        THEN: The MAG calibration command is sent with all-compass parameters
        """
        # pylint: disable=duplicate-code
        mock_master = MagicMock()
        mock_master.target_system = 1
        mock_master.target_component = 1
        mock_conn_mgr = Mock()
        mock_conn_mgr.master = mock_master
        # pylint: enable=duplicate-code

        commands_mgr = FlightControllerCommands(params_manager=Mock(), connection_manager=mock_conn_mgr)
        commands_mgr._send_command_and_wait_ack_with_result = MagicMock(return_value=(True, "", 0))

        with caplog.at_level("DEBUG"):
            success, error = commands_mgr.start_compass_calibration()
        assert caplog.messages == [
            "Sending compass calibration start command to target 1/1 with params p1=0 p2=1 p3=1",
            "Compass calibration start command confirmed",
        ]

        commands_mgr._send_command_and_wait_ack_with_result.assert_called_once()
        assert success is True
        assert error == ""
        args, kwargs = commands_mgr._send_command_and_wait_ack_with_result.call_args
        assert args[0] == mavutil.mavlink.MAV_CMD_DO_START_MAG_CAL
        assert kwargs["param1"] == 0
        assert kwargs["param2"] == 1
        assert kwargs["param3"] == 1
        assert tuple(kwargs[f"param{i}"] for i in range(1, 8)) == (0, 1, 1, 0, 0, 0, 0)
        assert kwargs["timeout"] == 5.0
        assert kwargs["capture_status_text"] is True
        assert kwargs["start_confirmation"][0] == "MAG_CAL_PROGRESS"

    def test_start_compass_calibration_surfaces_backend_rejection(self) -> None:
        """
        Backend command failures are surfaced with compass-calibration context.

        GIVEN: The flight controller rejects the calibration command
        WHEN: start_compass_calibration is called
        THEN: The returned error includes the calibration failure context
        """
        # pylint: disable=duplicate-code
        mock_master = MagicMock()
        mock_master.target_system = 1
        mock_master.target_component = 1
        mock_conn_mgr = Mock()
        mock_conn_mgr.master = mock_master
        # pylint: enable=duplicate-code

        commands_mgr = FlightControllerCommands(params_manager=Mock(), connection_manager=mock_conn_mgr)
        commands_mgr._send_command_and_wait_ack_with_result = MagicMock(return_value=(False, "MAVLink rejected", 4))

        success, error = commands_mgr.start_compass_calibration()

        assert success is False
        assert "Compass calibration start failed" in error
        assert "MAVLink rejected" in error

    def test_start_compass_calibration_accepts_active_progress_without_ack(self) -> None:
        """Active MAG_CAL_PROGRESS telemetry confirms the command when its ACK is lost."""
        mock_master = MagicMock()
        mock_master.target_system = 1
        mock_master.target_component = 1
        progress = MagicMock()
        progress.get_type.return_value = "MAG_CAL_PROGRESS"
        progress.cal_status = mavutil.mavlink.MAG_CAL_RUNNING_STEP_ONE
        progress.get_srcSystem.return_value = 1
        progress.get_srcComponent.return_value = 1
        mock_master.recv_match.side_effect = [None, progress, None]
        mock_conn_mgr = Mock(master=mock_master)
        commands_mgr = FlightControllerCommands(params_manager=Mock(), connection_manager=mock_conn_mgr)

        with patch("ardupilot_methodic_configurator.backend_flightcontroller_commands.time_time", side_effect=[0, 0, 6]):
            success, error = commands_mgr.start_compass_calibration()

        assert success is True
        assert error == ""

    def test_cancel_compass_calibration_returns_clear_error_when_disconnected(self, caplog: pytest.LogCaptureFixture) -> None:
        """
        The backend rejects compass calibration cancel requests without a connection.

        GIVEN: The flight controller connection is unavailable
        WHEN: cancel_compass_calibration is called
        THEN: The command is not sent
        AND: A clear connection error is returned
        """
        mock_conn_mgr = Mock()
        mock_conn_mgr.master = None
        commands_mgr = FlightControllerCommands(params_manager=Mock(), connection_manager=mock_conn_mgr)

        success, error = commands_mgr.cancel_compass_calibration()

        assert success is False
        assert error == "No flight controller connection available to cancel compass calibration"
        assert caplog.messages == [error]

    def test_cancel_compass_calibration_sends_expected_mavlink_command(self) -> None:
        """
        The backend sends the compass calibration cancel command with the expected parameters.

        GIVEN: The flight controller is connected
        WHEN: cancel_compass_calibration is called
        THEN: The MAG cancel command is sent for all compasses
        """
        # pylint: disable=duplicate-code
        mock_master = MagicMock()
        mock_master.target_system = 1
        mock_master.target_component = 1
        mock_conn_mgr = Mock()
        mock_conn_mgr.master = mock_master
        # pylint: enable=duplicate-code

        commands_mgr = FlightControllerCommands(params_manager=Mock(), connection_manager=mock_conn_mgr)
        commands_mgr.send_command_and_wait_ack = MagicMock(return_value=(True, ""))

        success, error = commands_mgr.cancel_compass_calibration()

        commands_mgr.send_command_and_wait_ack.assert_called_once()
        assert success is True
        assert error == ""
        args, kwargs = commands_mgr.send_command_and_wait_ack.call_args
        assert args == (mavutil.mavlink.MAV_CMD_DO_CANCEL_MAG_CAL,)
        assert tuple(kwargs[f"param{i}"] for i in range(1, 8)) == (0, 0, 0, 0, 0, 0, 0)
        assert kwargs["param1"] == 0
        assert kwargs["timeout"] == 5.0

    def test_cancel_compass_calibration_surfaces_backend_rejection(self) -> None:
        """
        Backend cancel failures are surfaced with compass-calibration context.

        GIVEN: The flight controller rejects the cancel command
        WHEN: cancel_compass_calibration is called
        THEN: The returned error includes the calibration failure context
        """
        # pylint: disable=duplicate-code
        mock_master = MagicMock()
        mock_master.target_system = 1
        mock_master.target_component = 1
        mock_conn_mgr = Mock()
        mock_conn_mgr.master = mock_master
        # pylint: enable=duplicate-code

        commands_mgr = FlightControllerCommands(params_manager=Mock(), connection_manager=mock_conn_mgr)
        commands_mgr.send_command_and_wait_ack = MagicMock(return_value=(False, "Rejected"))

        success, error = commands_mgr.cancel_compass_calibration()

        assert success is False
        assert "Compass calibration cancel failed" in error
        assert "Rejected" in error

    def test_get_compass_calibration_progress_ignores_non_calibration_messages(self, caplog: pytest.LogCaptureFixture) -> None:
        """
        Periodic and unrelated MAVLink messages should be ignored during polling.

        GIVEN: The MAVLink buffer contains heartbeat and unrelated messages
        WHEN: get_compass_calibration_progress is called
        THEN: The backend returns an empty progress list
        """
        mock_master = MagicMock()
        mock_master.recv_msg.side_effect = [
            MagicMock(get_type=MagicMock(return_value="HEARTBEAT")),
            MagicMock(get_type=MagicMock(return_value="TIMESYNC")),
            MagicMock(get_type=MagicMock(return_value="PARAM_VALUE")),
            MagicMock(get_type=MagicMock(return_value="UNKNOWN")),
            None,
        ]
        mock_conn_mgr = Mock()
        mock_conn_mgr.master = mock_master

        commands_mgr = FlightControllerCommands(params_manager=Mock(), connection_manager=mock_conn_mgr)

        with caplog.at_level("DEBUG"):
            result = commands_mgr.get_compass_calibration_progress()
        assert caplog.messages == ["Ignoring non calibration MAVLink message during compass calibration poll: UNKNOWN"]

        assert not result

    def test_get_compass_calibration_progress_preserves_mixed_progress_and_report_messages(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """
        Progress polling should drain raw messages without discarding non-report updates.

        GIVEN: The MAVLink buffer contains both progress and report messages
        WHEN: get_compass_calibration_progress is called
        THEN: Both message types are returned in the order they were received
        AND: The backend does not filter progress away while looking for reports
        """
        mock_master = MagicMock()
        mock_master.target_system = 1
        mock_master.target_component = 1

        mock_progress = MagicMock()
        mock_progress.get_type.return_value = "MAG_CAL_PROGRESS"
        mock_progress.compass_id = 0
        mock_progress.cal_status = 1
        mock_progress.completion_pct = 42
        mock_progress.direction_x = 1
        mock_progress.direction_y = 2
        mock_progress.direction_z = 3

        mock_report = MagicMock()
        mock_report.get_type.return_value = "MAG_CAL_REPORT"
        mock_report.compass_id = 0
        mock_report.cal_status = 4
        mock_report.fitness = 0.12
        mock_report.autosaved = True

        mock_master.recv_msg.side_effect = [mock_progress, mock_report, None]

        mock_conn_mgr = Mock()
        mock_conn_mgr.master = mock_master

        commands_mgr = FlightControllerCommands(params_manager=Mock(), connection_manager=mock_conn_mgr)

        with caplog.at_level("DEBUG"):
            result = commands_mgr.get_compass_calibration_progress()
        assert caplog.messages == [
            "Compass calibration progress queued for compass 0: pct=42 status=1",
            "Compass calibration report queued for compass 0: status=4 saved=True",
        ]

        assert result == [
            {
                "type": "PROGRESS",
                "compass_id": 0,
                "status": 1,
                "completion_pct": 42,
                "direction_x": 1,
                "direction_y": 2,
                "direction_z": 3,
            },
            {
                "type": "REPORT",
                "compass_id": 0,
                "status": 4,
                "fitness": 0.12,
                "saved": True,
            },
        ]

    def test_get_compass_calibration_progress_surfaces_status_text_feedback(self, caplog: pytest.LogCaptureFixture) -> None:
        """
        Progress polling should preserve calibration status text as user feedback.

        GIVEN: The MAVLink buffer contains a compass-related STATUSTEXT
        WHEN: get_compass_calibration_progress is called
        THEN: The status text is returned with the compass id if it can be inferred
        """
        mock_master = MagicMock()
        mock_master.target_system = 1
        mock_master.target_component = 1

        mock_status = MagicMock()
        mock_status.get_type.return_value = "STATUSTEXT"
        mock_status.text = "Mag(0) good orientation: 12 21.2"
        mock_status.severity = 6

        mock_master.recv_msg.side_effect = [mock_status, None]

        mock_conn_mgr = Mock()
        mock_conn_mgr.master = mock_master

        commands_mgr = FlightControllerCommands(params_manager=Mock(), connection_manager=mock_conn_mgr)

        with caplog.at_level("DEBUG"):
            result = commands_mgr.get_compass_calibration_progress()
        assert caplog.messages == [
            "Compass calibration status text received: severity=6 text=Mag(0) good orientation: 12 21.2"
        ]

        assert result == [
            {
                "type": "STATUS_TEXT",
                "compass_id": 0,
                "status": 6,
                "text": "Mag(0) good orientation: 12 21.2",
            },
        ]

    def test_get_compass_calibration_progress_uses_default_compass_id_when_status_text_has_no_marker(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """
        Status text without an embedded compass index should still be surfaced.

        GIVEN: The MAVLink buffer contains a STATUSTEXT message without Mag(n) notation
        WHEN: get_compass_calibration_progress is called
        THEN: The status text is surfaced with compass_id set to None
        """
        mock_master = MagicMock()
        mock_master.target_system = 1
        mock_master.target_component = 1

        mock_status = MagicMock()
        mock_status.get_type.return_value = "STATUSTEXT"
        mock_status.text = "Calibration still running"
        mock_status.severity = 5

        mock_master.recv_msg.side_effect = [mock_status, None]

        mock_conn_mgr = Mock()
        mock_conn_mgr.master = mock_master
        commands_mgr = FlightControllerCommands(params_manager=Mock(), connection_manager=mock_conn_mgr)

        with caplog.at_level("DEBUG"):
            result = commands_mgr.get_compass_calibration_progress()
        assert caplog.messages == ["Compass calibration status text received: severity=5 text=Calibration still running"]

        assert result == [{"type": "STATUS_TEXT", "compass_id": None, "status": 5, "text": "Calibration still running"}]

    def test_get_compass_calibration_progress_recovers_from_recv_errors(self, caplog: pytest.LogCaptureFixture) -> None:
        """
        Read errors should not crash the polling loop.

        GIVEN: recv_msg raises an exception while polling
        WHEN: get_compass_calibration_progress is called
        THEN: The backend returns whatever it collected so far
        """
        mock_master = MagicMock()
        mock_master.target_system = 1
        mock_master.target_component = 1
        mock_master.recv_msg.side_effect = RuntimeError("boom")

        mock_conn_mgr = Mock()
        mock_conn_mgr.master = mock_master
        commands_mgr = FlightControllerCommands(params_manager=Mock(), connection_manager=mock_conn_mgr)

        with caplog.at_level("DEBUG"):
            result = commands_mgr.get_compass_calibration_progress()
        assert caplog.messages == ["Error reading compass calibration progress: boom"]

        assert not result

    def test_get_compass_calibration_progress_returns_empty_when_disconnected(self) -> None:
        """
        Polling should be a no-op when the flight controller is unavailable.

        GIVEN: The flight controller connection is unavailable
        WHEN: get_compass_calibration_progress is called
        THEN: An empty list is returned
        """
        mock_conn_mgr = Mock()
        mock_conn_mgr.master = None
        commands_mgr = FlightControllerCommands(params_manager=Mock(), connection_manager=mock_conn_mgr)

        assert not commands_mgr.get_compass_calibration_progress()


@pytest.mark.parametrize(
    ("info_system", "info_component", "target_system", "target_component", "source", "status", "accepted"),
    [
        ("1", "1", 1, 0, (1, 1), 1, True),
        ("1", "1", 1, 0, (1, 1), 2, True),
        ("1", "1", 1, 0, (1, 1), 3, True),
        ("1", "1", 1, 0, (1, 1), 0, False),
        ("1", "1", 1, 0, (1, 1), 4, False),
        ("1", "1", 1, 0, (2, 1), 2, False),
        ("1", "1", 1, 0, (1, 42), 2, False),
        ("42", "2", 1, 1, (42, 2), 2, True),
        ("", "", 42, 2, (42, 2), 2, True),
        ("", "", 42, 2, (42, 3), 2, False),
        ("", "", 42, 0, (42, 1), 2, True),
        ("0", "1", 1, 1, (0, 1), 2, False),
    ],
)
def test_only_active_compass_telemetry_from_the_selected_controller_confirms_start(  # pylint: disable=too-many-arguments,too-many-positional-arguments
    info_system: str,
    info_component: str,
    target_system: int,
    target_component: int,
    source: tuple[int, int],
    status: int,
    accepted: bool,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """
    Only the selected controller's active calibration confirms startup.

    GIVEN: An unacknowledged start and calibration telemetry with a source and status
    WHEN: The acknowledgement window closes
    THEN: Only the selected controller's active calibration confirms startup
    """
    master = MagicMock(target_system=target_system, target_component=target_component)
    progress = mavutil.mavlink.MAVLink_mag_cal_progress_message(0, 1, status, 0, 10, [0] * 10, 0, 0, 0)
    progress._header.srcSystem, progress._header.srcComponent = source
    master.recv_match.side_effect = [None, progress]
    connection = Mock(master=master, info=Mock(system_id=info_system, component_id=info_component))
    commands = FlightControllerCommands(params_manager=Mock(), connection_manager=connection)
    with (
        patch("ardupilot_methodic_configurator.backend_flightcontroller_commands.time_time", side_effect=[0, 0, 6]),
        caplog.at_level("DEBUG"),
    ):
        success, detail = commands.start_compass_calibration()
    assert success is accepted
    assert detail == ("" if accepted else "Compass calibration start failed: Command acknowledgment timeout after 5.0 seconds")
    if accepted:
        assert "Command start confirmed by telemetry after acknowledgment timeout" in caplog.messages

    assert all(
        entry.kwargs == {"type": ["COMMAND_ACK", "STATUSTEXT", "MAG_CAL_PROGRESS"], "blocking": False}
        for entry in master.recv_match.call_args_list
    )
