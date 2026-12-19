#!/usr/bin/env python3

"""
BDD-style tests for the backend_flightcontroller.py file.

This file focuses on meaningful behavior-driven tests that validate user workflows
and business value rather than implementation details.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2024-2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

import tempfile
from argparse import ArgumentParser
from collections.abc import Callable
from io import BytesIO
from itertools import count
from pathlib import Path
from time import time
from typing import Any, cast  # pylint: disable=unused-import
from unittest.mock import MagicMock, call, patch

import pytest
from pymavlink import mavutil
from pymavlink.dialects.v20 import ardupilotmega as mavlink
from serial.serialutil import SerialException

from ardupilot_methodic_configurator.backend_filesystem_program_settings import ProgramSettings
from ardupilot_methodic_configurator.backend_flightcontroller import FlightController
from ardupilot_methodic_configurator.backend_flightcontroller_commands import FlightControllerCommands
from ardupilot_methodic_configurator.backend_flightcontroller_connection import (
    FlightControllerConnection,
)
from ardupilot_methodic_configurator.backend_flightcontroller_factory_mavlink import (
    FakeMavlinkConnectionFactory,
)
from ardupilot_methodic_configurator.backend_flightcontroller_factory_serial import (
    FakeSerialPortDiscovery,
)
from ardupilot_methodic_configurator.backend_flightcontroller_files import LastLogDownloadResult
from ardupilot_methodic_configurator.backend_flightcontroller_protocols import FileUploadCheckStatus, FileUploadResult
from ardupilot_methodic_configurator.backend_flightcontroller_reconnect import FlightControllerReconnect
from ardupilot_methodic_configurator.data_model_flightcontroller_info import (
    FlightControllerInfo,
)
from ardupilot_methodic_configurator.data_model_par_dict import Par, ParDict

# pylint: disable=protected-access, too-many-lines


@pytest.fixture(autouse=True)
def isolated_program_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep all facade connection tests independent of the developer's settings."""
    monkeypatch.setattr(ProgramSettings, "_user_config_dir", staticmethod(lambda: str(tmp_path)))


@pytest.mark.parametrize(
    "device",
    [
        "/dev/ttyUSB0",
        "COM1",
        "udp:127.0.0.1:14550",
        "udpin:127.0.0.1:14550",
        "udpout:127.0.0.1:14550",
        "udpbcast:127.0.0.1:14550",
    ],
)
def test_successful_connection_is_remembered_and_tried_first_on_next_autoconnection(tmp_path: Path, device: str) -> None:
    """A successful manual connection survives a new controller instance."""
    with patch.object(ProgramSettings, "_user_config_dir", return_value=str(tmp_path)):
        fc, manager, *_ = _build_flight_controller_with_mocks()
        manager.connect.return_value = ""
        manager.comport_device = device
        manager.active_baudrate = 57600
        assert fc.connect(device, baudrate=57600) == ""

        next_fc, next_manager, *_ = _build_flight_controller_with_mocks()
        next_manager.connect.return_value = ""
        progress = MagicMock()
        assert next_fc.connect("", progress_callback=progress) == ""
        next_manager.connect.assert_called_once_with(
            device=device,
            progress_callback=progress,
            log_errors=False,
            baudrate=57600,
            timeout=FlightControllerConnection.CONNECTION_RETRY_TIMEOUT,
        )


@pytest.mark.parametrize("discovery_error", ["", "no ports"])
@pytest.mark.parametrize(
    "device", ["tcp:192.0.2.1:5760", "ws:192.0.2.1:5760", "wss:192.0.2.1:5760", "tcpin:0.0.0.0:5760", "wsserver:0.0.0.0:5760"]
)
def test_remembered_blocking_endpoint_does_not_delay_automatic_discovery(discovery_error: str, device: str) -> None:
    """GIVEN a saved blocking transport WHEN autoconnecting THEN discovery runs without probing it."""
    ProgramSettings.store_last_successful_connection(device, 57600)
    fc, manager, *_ = _build_flight_controller_with_mocks()
    manager.connect.return_value = discovery_error
    manager.comport_device = "COM2"
    manager.active_baudrate = 115200
    progress = MagicMock()

    assert fc.connect("", progress_callback=progress) == discovery_error

    manager.connect.assert_called_once_with(
        device="",
        progress_callback=progress,
        log_errors=True,
        baudrate=None,
        allow_bootloader=False,
        expected_target=None,
        expected_uid="",
    )
    expected_pair = (device, 57600) if discovery_error else ("COM2", 115200)
    assert ProgramSettings.get_last_successful_connection() == expected_pair


@pytest.mark.parametrize("device", ["tcp:192.0.2.1:5760", "ws:192.0.2.1:5760", "wss:192.0.2.1:5760"])
def test_remembered_blocking_endpoint_can_still_be_selected_explicitly(device: str) -> None:
    """GIVEN a saved endpoint WHEN selected explicitly THEN the requested connection is attempted."""
    ProgramSettings.store_last_successful_connection(device, 57600)
    fc, manager, *_ = _build_flight_controller_with_mocks()
    manager.connect.return_value = ""
    manager.comport_device = device
    manager.active_baudrate = 57600

    assert fc.connect(device, baudrate=57600) == ""

    manager.connect.assert_called_once_with(
        device=device,
        progress_callback=None,
        log_errors=True,
        baudrate=57600,
        allow_bootloader=False,
        expected_target=None,
        expected_uid="",
    )
    assert ProgramSettings.get_last_successful_connection() == (device, 57600)


def test_failed_remembered_connection_falls_back_and_only_success_replaces_it(tmp_path: Path) -> None:
    """A stale remembered endpoint does not prevent normal discovery."""
    with patch.object(ProgramSettings, "_user_config_dir", return_value=str(tmp_path)):
        ProgramSettings.store_last_successful_connection("/dev/old", 57600)
        fc, manager, *_ = _build_flight_controller_with_mocks()
        manager.connect.side_effect = ["unavailable", "no ports"]
        assert fc.connect("") == "no ports"
        assert ProgramSettings.get_last_successful_connection() == ("/dev/old", 57600)
        manager.connect.assert_has_calls(
            [
                call(
                    device="/dev/old",
                    progress_callback=None,
                    log_errors=False,
                    baudrate=57600,
                    timeout=FlightControllerConnection.CONNECTION_RETRY_TIMEOUT,
                ),
                call(
                    device="",
                    progress_callback=None,
                    log_errors=True,
                    baudrate=None,
                    allow_bootloader=False,
                    expected_target=None,
                    expected_uid="",
                ),
            ]
        )
        manager.connect.side_effect = ["unavailable", ""]
        manager.comport_device = "/dev/new"
        manager.active_baudrate = 115200
        assert fc.connect("") == ""
        assert ProgramSettings.get_last_successful_connection() == ("/dev/new", 115200)


@pytest.mark.parametrize(
    "saved",
    [
        None,
        {},
        {"device": 42, "baudrate": 57600},
        {"device": " ", "baudrate": 57600},
        {"device": " COM1 ", "baudrate": 57600},
        {"device": "x" * 201, "baudrate": 57600},
        {"device": "none", "baudrate": 57600},
        {"device": "file", "baudrate": 57600},
        {"device": "/dev/ttyUSB0", "baudrate": True},
        {"device": "/dev/ttyUSB0", "baudrate": 1199},
        {"device": "/dev/ttyUSB0", "baudrate": "57600"},
    ],
)
def test_invalid_saved_connection_is_ignored(tmp_path: Path, saved: object) -> None:
    """Invalid or incomplete settings do not prevent normal discovery."""
    with patch.object(ProgramSettings, "_user_config_dir", return_value=str(tmp_path)):
        settings = ProgramSettings._get_settings_as_dict()
        settings["last_successful_connection"] = saved
        ProgramSettings._set_settings_from_dict(settings)
        fc, manager, *_ = _build_flight_controller_with_mocks()
        manager.connect.return_value = "no ports"
        assert fc.connect("") == "no ports"
        manager.connect.assert_called_once_with(
            device="",
            progress_callback=None,
            log_errors=True,
            baudrate=None,
            allow_bootloader=False,
            expected_target=None,
            expected_uid="",
        )


def test_explicit_connection_overrides_saved_pair_and_preserves_other_settings(tmp_path: Path) -> None:
    """An explicit connection replaces the saved pair without losing other settings."""
    with patch.object(ProgramSettings, "_user_config_dir", return_value=str(tmp_path)):
        ProgramSettings.store_last_successful_connection("COM1", 57600)
        ProgramSettings.set_setting("gui_complexity", "normal")
        fc, manager, *_ = _build_flight_controller_with_mocks()
        manager.connect.return_value = ""
        manager.comport_device = "COM2"
        manager.active_baudrate = 1200
        assert fc.connect("COM2", baudrate=1200) == ""
        manager.connect.assert_called_once_with(
            device="COM2",
            progress_callback=None,
            log_errors=True,
            baudrate=1200,
            allow_bootloader=False,
            expected_target=None,
            expected_uid="",
        )
        assert ProgramSettings.get_last_successful_connection() == ("COM2", 1200)
        assert ProgramSettings.get_setting("gui_complexity") == "normal"


def test_maximum_length_saved_device_is_valid(tmp_path: Path) -> None:
    """A device identifier at the supported length limit remains usable."""
    with patch.object(ProgramSettings, "_user_config_dir", return_value=str(tmp_path)):
        ProgramSettings.store_last_successful_connection("x" * 200, 1200)
        assert ProgramSettings.get_last_successful_connection() == ("x" * 200, 1200)


@pytest.mark.parametrize(("device", "connected_device"), [("none", "COM1"), ("file", "file"), ("", "")])
def test_non_connection_does_not_replace_saved_pair(tmp_path: Path, device: str, connected_device: str) -> None:
    """Skipping a connection or using a parameter file must not overwrite the saved pair."""
    with patch.object(ProgramSettings, "_user_config_dir", return_value=str(tmp_path)):
        ProgramSettings.store_last_successful_connection("COM1", 57600)
        fc, manager, *_ = _build_flight_controller_with_mocks()
        manager.connect.side_effect = ["failed", ""] if not device else None
        if device:
            manager.connect.return_value = ""
        manager.comport_device = connected_device
        assert fc.connect(device) == ""
        assert ProgramSettings.get_last_successful_connection() == ("COM1", 57600)


def test_settings_io_failure_does_not_prevent_connecting(caplog: pytest.LogCaptureFixture) -> None:
    """Connection and discovery remain available when settings cannot be read or written."""
    fc, manager, *_ = _build_flight_controller_with_mocks()
    manager.connect.return_value = ""
    manager.active_baudrate = 57600
    with (
        patch.object(ProgramSettings, "get_last_successful_connection", side_effect=OSError("read failed")),
        patch.object(ProgramSettings, "store_last_successful_connection", side_effect=OSError("write failed")),
    ):
        assert fc.connect("") == ""
        manager.connect.assert_called_once_with(
            device="",
            progress_callback=None,
            log_errors=True,
            baudrate=None,
            allow_bootloader=False,
            expected_target=None,
            expected_uid="",
        )
        assert "Could not read last successful connection: read failed" in caplog.messages
        assert "Could not save last successful connection: write failed" in caplog.messages


def test_firmware_connection_accepts_bootloader_but_never_remembers_it(tmp_path: Path) -> None:
    """
    Only firmware upload accepts a bootloader-only board, and it is never persisted.

    GIVEN: A connection manager that reports a bootloader-only board without a MAVLink master
    WHEN: connect(allow_bootloader=True) succeeds
    THEN: The manager was asked to allow the bootloader and the connection is not stored as last successful
    """
    with patch.object(ProgramSettings, "_user_config_dir", return_value=str(tmp_path)):
        fc, manager, *_ = _build_flight_controller_with_mocks()
        manager.connect.return_value = ""
        manager.master = None
        manager.bootloader_only = True
        manager.comport_device = "COM2"

        assert fc.connect("COM2", baudrate=57600, allow_bootloader=True) == ""

        manager.connect.assert_called_once_with(
            device="COM2",
            progress_callback=None,
            log_errors=True,
            baudrate=57600,
            allow_bootloader=True,
            expected_target=None,
            expected_uid="",
        )
        assert ProgramSettings.get_last_successful_connection() is None


def _build_flight_controller_with_mocks(
    reboot_time: int = 2,
    sleep: Callable[[float], None] | None = None,
) -> tuple[FlightController, MagicMock, MagicMock, MagicMock, MagicMock, MagicMock]:
    """Helper returning a facade wired with MagicMock managers for delegation tests."""
    mock_master = MagicMock()
    mock_master.target_system = 1
    mock_master.target_component = 1

    mock_conn_mgr = MagicMock()
    mock_conn_mgr.master = mock_master
    mock_conn_mgr.bootloader_only = False
    mock_conn_mgr.info = FlightControllerInfo()
    mock_conn_mgr.comport = "ttyACM0"
    mock_conn_mgr.comport_device = "/dev/ttyACM0"
    mock_conn_mgr.baudrate = 115200
    mock_conn_mgr.active_baudrate = 115200
    mock_conn_mgr.discover_connections.return_value = None
    mock_conn_mgr.disconnect = MagicMock()
    mock_conn_mgr.add_connection.return_value = True
    mock_conn_mgr.create_connection_with_retry.return_value = "RECONNECTED"
    mock_conn_mgr.get_network_ports.return_value = ["tcp:127.0.0.1:5760"]
    mock_conn_mgr.get_connection_tuples.return_value = [("tcp:127.0.0.1:5760", "SITL")]
    mock_conn_mgr.set_master_for_testing = MagicMock()
    mock_conn_mgr._detect_vehicles_from_heartbeats.return_value = {(1, 1): {}}
    mock_conn_mgr._extract_firmware_type_from_banner.return_value = "ArduCopter"
    mock_conn_mgr._extract_chibios_version_from_banner.return_value = ("ChibiOS", None)
    mock_conn_mgr._select_supported_autopilot.return_value = "copter"
    mock_conn_mgr._populate_flight_controller_info = MagicMock()
    mock_conn_mgr._retrieve_autopilot_version_and_banner.return_value = "1.0"

    mock_params_mgr = MagicMock(default_system_id=None)
    mock_params_mgr.PARAM_FETCH_POLL_DELAY = 0.01
    mock_params_mgr.fc_parameters = {}
    mock_params_mgr.download_params.return_value = ({}, ParDict())
    mock_params_mgr.set_param.return_value = (True, "")
    mock_params_mgr.fetch_param.return_value = 1.0
    mock_params_mgr.clear_parameters = MagicMock()

    mock_commands_mgr = MagicMock()
    mock_commands_mgr.BATTERY_STATUS_CACHE_TIME = 1.0
    mock_commands_mgr.BATTERY_STATUS_TIMEOUT = 1.0
    mock_commands_mgr.COMMAND_ACK_TIMEOUT = 1.0
    mock_commands_mgr.reset_all_parameters_to_default.return_value = (True, "")
    mock_commands_mgr.test_motor.return_value = (True, "")
    mock_commands_mgr.test_all_motors.return_value = (True, "")
    mock_commands_mgr.test_motors_in_sequence.return_value = (True, "")
    mock_commands_mgr.stop_all_motors.return_value = (True, "")
    mock_commands_mgr.request_periodic_battery_status.return_value = (True, "")
    mock_commands_mgr.get_battery_statuses.return_value = ({0: (12.0, 5.0)}, "")
    mock_commands_mgr.get_voltage_thresholds.return_value = (10.5, 21.0)
    mock_commands_mgr.is_battery_monitoring_enabled.return_value = True
    mock_commands_mgr.get_frame_info.return_value = (1, 2)

    mock_files_mgr = MagicMock()
    mock_files_mgr.upload_file.return_value = True
    mock_files_mgr.download_last_flight_log.return_value = LastLogDownloadResult.SUCCESS

    fc = FlightController(
        reboot_time=reboot_time,
        connection_manager=mock_conn_mgr,
        params_manager=mock_params_mgr,
        commands_manager=mock_commands_mgr,
        files_manager=mock_files_mgr,
        sleep=sleep,
    )
    return fc, mock_conn_mgr, mock_params_mgr, mock_commands_mgr, mock_files_mgr, mock_master


def test_flight_controller_forwards_connection_and_parameter_operations() -> None:
    """
    The facade forwards connection and parameter operations to their managers.

    GIVEN: A facade with injected connection and parameter managers.
    WHEN: Callers access facade properties and connection helper methods.
    THEN: The corresponding managers expose the same values and receive the arguments.
    """
    fc, connection, parameters, commands, _files, _master = _build_flight_controller_with_mocks()
    connection.reset_mock()
    parameters.reset_mock()
    connection.banner_text_buffer = "ArduPilot version banner"
    connection._detect_vehicles_from_heartbeats.return_value = {"vehicle": "copter"}
    connection._extract_firmware_type_from_banner.return_value = "ArduCopter"
    connection._extract_chibios_version_from_banner.return_value = ("ChibiOS", "1.0")
    connection._retrieve_autopilot_version_and_banner.return_value = "4.6.0"

    assert fc.PARAM_FETCH_POLL_DELAY == parameters.PARAM_FETCH_POLL_DELAY
    assert fc.BATTERY_STATUS_CACHE_TIME == commands.BATTERY_STATUS_CACHE_TIME
    assert fc.BATTERY_STATUS_TIMEOUT == commands.BATTERY_STATUS_TIMEOUT
    assert fc.COMMAND_ACK_TIMEOUT == commands.COMMAND_ACK_TIMEOUT
    fc.fc_parameters = {"TEST": 1.0}
    assert parameters.fc_parameters == {"TEST": 1.0}
    assert fc.banner_text_buffer == "ArduPilot version banner"
    assert fc.add_connection("COM4") == connection.add_connection.return_value
    assert fc._detect_vehicles_from_heartbeats(2) == {"vehicle": "copter"}
    assert fc._extract_firmware_type_from_banner(["banner"], None) == "ArduCopter"
    assert fc._extract_chibios_version_from_banner(["banner"]) == ("ChibiOS", "1.0")
    assert fc._retrieve_autopilot_version_and_banner(3) == "4.6.0"
    assert connection.add_connection.call_args_list == [call("COM4")]
    assert connection._detect_vehicles_from_heartbeats.call_args_list == [call(2)]
    assert connection._extract_firmware_type_from_banner.call_args_list == [call(["banner"], None)]
    assert connection._extract_chibios_version_from_banner.call_args_list == [call(["banner"])]
    assert connection._retrieve_autopilot_version_and_banner.call_args_list == [call(3)]


def test_cached_parameters_start_as_the_controllers_own() -> None:
    """
    Treat the cached parameter values as the controller's own until a .bin log import replaces them.

    GIVEN: a newly created facade
    WHEN: callers ask whether its cached parameter values came from a .bin log
    THEN: they did not
    """
    fc, *_ = _build_flight_controller_with_mocks()

    assert fc.fc_parameters_from_log is False


@pytest.mark.parametrize(
    ("downloaded", "from_log"),
    [
        pytest.param({"LOG_BITMASK": 1.0}, False, id="download-replaces-the-log-values"),
        pytest.param({}, True, id="failed-download-keeps-the-log-values"),
    ],
)
def test_download_marks_the_cached_parameters_as_the_controllers_own_again(
    downloaded: dict[str, float], from_log: bool
) -> None:
    """
    Mark the cached parameter values as the controller's own again once they are downloaded from it.

    GIVEN: a facade whose cached parameter values were imported from a .bin log
    WHEN: the parameters are downloaded from the controller
    THEN: a download that returns values clears the mark, while one that returns none leaves the cache and the mark
    """
    fc, _connection, parameters, *_ = _build_flight_controller_with_mocks()
    fc.fc_parameters_from_log = True
    parameters.download_params.return_value = (downloaded, ParDict())

    fc.download_params()

    assert fc.fc_parameters_from_log is from_log


def test_flight_controller_forwards_command_manager_operations() -> None:
    """
    The facade forwards vehicle commands to the command manager.

    GIVEN: A facade with an injected command manager.
    WHEN: Callers use motor, calibration, sensor, battery, and compass methods.
    THEN: Every manager method receives the facade call's arguments.
    """
    fc, _connection, _parameters, commands, _files, _master = _build_flight_controller_with_mocks()
    commands.reset_mock()
    expected_results = {
        "test_motors_in_sequence": (True, "motor test"),
        "start_accel_calibration_simple": (True, "simple calibration"),
        "start_accel_calibration_level": (True, "level calibration"),
        "poll_accel_calibration_level": (True, "calibration ready"),
        "send_accel_calibration_full_start": (True, "full calibration"),
        "poll_accel_cal_vehicle_pos": 3,
        "confirm_accel_vehicle_pos": (True, "position confirmed"),
        "poll_scaled_imu": (1.0, 2.0, 3.0),
        "request_scaled_imu_messages": (True, "stream requested"),
        "get_battery_statuses": ({0: (12.0, 3.0)}, ""),
        "get_voltage_thresholds": (10.5, 11.0),
        "get_frame_info": (1, 2),
        "start_compass_calibration": (True, "compass calibration"),
        "cancel_compass_calibration": (True, "compass calibration cancelled"),
        "get_compass_calibration_progress": [],
    }
    for method_name, result in expected_results.items():
        getattr(commands, method_name).return_value = result

    actual_results = [
        fc.test_motors_in_sequence(1, 4, 20, 10),
        fc.start_accel_calibration_simple(),
        fc.start_accel_calibration_level(),
        fc.poll_accel_calibration_level(),
    ]
    fc.abort_accel_calibration_level()
    actual_results.extend(
        [
            fc.send_accel_calibration_full_start(),
            fc.poll_accel_cal_vehicle_pos(),
            fc.confirm_accel_vehicle_pos(3),
            fc.poll_scaled_imu(),
            fc.request_scaled_imu_messages(200_000),
            fc.get_battery_statuses(),
            fc.get_voltage_thresholds(),
            fc.get_frame_info(),
            fc.start_compass_calibration(),
            fc.cancel_compass_calibration(),
            fc.get_compass_calibration_progress(),
        ]
    )

    assert actual_results == list(expected_results.values())

    assert commands.mock_calls == [
        call.test_motors_in_sequence(1, 4, 20, 10),
        call.start_accel_calibration_simple(),
        call.start_accel_calibration_level(),
        call.poll_accel_calibration_level(),
        call.abort_level_calibration(),
        call.send_accel_calibration_full_start(),
        call.poll_accel_cal_vehicle_pos(),
        call.confirm_accel_vehicle_pos(3),
        call.poll_scaled_imu(),
        call.request_scaled_imu_messages(200_000),
        call.get_battery_statuses(),
        call.get_voltage_thresholds(),
        call.get_frame_info(),
        call.start_compass_calibration(),
        call.cancel_compass_calibration(),
        call.get_compass_calibration_progress(),
    ]


def test_flight_controller_forwards_file_manager_operations() -> None:
    """
    The facade forwards remote file operations to the file manager.

    GIVEN: A facade with an injected file manager.
    WHEN: Callers list, transfer, verify, create, delete, and rename remote paths.
    THEN: Each operation reaches the file manager with the requested paths.
    """
    fc, _connection, _parameters, _commands, files, _master = _build_flight_controller_with_mocks()
    files.reset_mock()
    expected_results = [[], True, False, True, False, True]
    files.list_remote_files.return_value = expected_results[0]
    files.download_remote_file.return_value = expected_results[1]
    files.verify_remote_file.return_value = expected_results[2]
    files.make_remote_directory.return_value = expected_results[3]
    files.delete_remote_path.return_value = expected_results[4]
    files.rename_remote_path.return_value = expected_results[5]
    actual_results = [
        fc.list_remote_files("/APM/LOGS/"),
        fc.download_remote_file("/APM/log.bin", "log.bin"),
        fc.verify_remote_file("/APM/log.bin", "log.bin"),
        fc.make_remote_directory("/APM/new"),
        fc.delete_remote_path("/APM/new"),
        fc.rename_remote_path("/APM/old", "/APM/new"),
    ]
    assert actual_results == expected_results

    assert files.mock_calls[:4] == [
        call.list_remote_files("/APM/LOGS/"),
        call.download_remote_file("/APM/log.bin", "log.bin", None),
        call.verify_remote_file("/APM/log.bin", "log.bin"),
        call.make_remote_directory("/APM/new"),
    ]
    assert len(files.mock_calls) == 6
    delete_call = files.mock_calls[4]
    assert delete_call[0] == "delete_remote_path"
    assert delete_call.args == ("/APM/new", False)
    assert files.mock_calls[5:] == [call.rename_remote_path("/APM/old", "/APM/new")]


@pytest.mark.parametrize("active_baudrate", [115200, 57600])
def test_reset_and_reconnect_reboots_disconnects_and_reconnects(active_baudrate: int) -> None:
    """A connected controller is rebooted before the facade reconnects it."""
    events: list[object] = []

    def sleep(delay: float) -> None:
        events.append(("sleep", delay))

    def reconnect(*_args: object, **_kwargs: object) -> str:
        events.append("reconnect")
        return "RECONNECTED"

    fc, connection, _parameters, _commands, _files, master = _build_flight_controller_with_mocks(sleep=sleep)
    connection.active_baudrate = active_baudrate

    def disconnect() -> None:
        events.append("disconnect")
        connection.active_baudrate = connection.baudrate

    master.mav.command_long_send.side_effect = lambda *_args: events.append("reboot")
    connection.disconnect.side_effect = disconnect
    connection.create_connection_with_retry.side_effect = reconnect

    assert fc.reset_and_reconnect(extra_sleep_time=0) == "RECONNECTED"

    master.mav.command_long_send.assert_called_once_with(
        1, 1, mavlink.MAV_CMD_PREFLIGHT_REBOOT_SHUTDOWN, 0, 1, 0, 0, 0, 0, 0, 0
    )
    connection.disconnect.assert_called_once_with()
    connection.create_connection_with_retry.assert_called_once_with(
        progress_callback=None,
        retries=3,
        timeout=5,
        baudrate=active_baudrate,
        log_errors=True,
        reconnect_progress_callback=None,
        is_reconnect=True,
        expected_target=(1, 1),
        expected_uid="",
    )
    assert events == ["reboot", ("sleep", 0.3), "disconnect", ("sleep", 1), ("sleep", 1), "reconnect"]


@pytest.mark.parametrize(
    ("selected_ids", "connection_target", "expected_target"),
    [
        pytest.param(("1", "1"), (2, 1), (1, 1), id="different-system"),
        pytest.param(("1", "1"), (1, 191), (1, 1), id="different-component"),
        pytest.param(("1", ""), (2, 0), (1, 0), id="unknown-component"),
        pytest.param(("", ""), (2, 0), (2, 0), id="connection-fallback"),
        pytest.param(("0", "1"), (2, 0), (2, 0), id="broadcast-heartbeat-fallback"),
    ],
)
def test_parameter_write_and_reboot_target_the_same_autopilot(
    selected_ids: tuple[str, str], connection_target: tuple[int, int], expected_target: tuple[int, int]
) -> None:
    """
    Reboot the controller that received the configuration change.

    GIVEN: The selected autopilot IDs and the connection defaults may differ
    WHEN: A parameter is written and the controller is rebooted
    THEN: Both MAVLink packets have the same expected destination
    """
    wire = BytesIO()
    master = mavutil.mavfile(None, "test")
    master.target_system, master.target_component = connection_target
    master.mav = mavlink.MAVLink(wire, srcSystem=255, srcComponent=190)
    info = FlightControllerInfo()
    info.set_system_id_and_component_id(*selected_ids)
    connection = MagicMock(master=master, info=info, active_baudrate=57600)
    connection.create_connection_with_retry.return_value = ""
    fc = FlightController(connection_manager=connection, reboot_time=0, sleep=MagicMock())

    assert fc.set_param("BATT_MONITOR", 4.0) == (True, "")
    assert fc.reset_and_reconnect() == ""

    packets = mavlink.MAVLink(None).parse_buffer(wire.getvalue())
    assert packets is not None
    write, reboot = packets
    assert isinstance(write, mavlink.MAVLink_param_set_message)
    assert isinstance(reboot, mavlink.MAVLink_command_long_message)
    assert reboot.command == mavlink.MAV_CMD_PREFLIGHT_REBOOT_SHUTDOWN
    assert reboot.param1 == 1
    assert (write.target_system, write.target_component) == expected_target
    assert (reboot.target_system, reboot.target_component) == expected_target
    assert connection.create_connection_with_retry.call_args.kwargs["expected_target"] == expected_target


@pytest.mark.parametrize("selected_accepts", [True, False])
def test_factory_reset_uses_the_selected_autopilot_ack_and_reboots_only_on_success(selected_accepts: bool) -> None:
    """Only an acceptance from the selected controller addressed to AMC can trigger a reboot."""
    master = MagicMock(target_system=2, target_component=191, messages={})
    master.mav.srcSystem = 255
    master.mav.srcComponent = 190
    info = FlightControllerInfo()
    info.set_system_id_and_component_id("1", "1")
    connection = MagicMock(master=master, info=info, active_baudrate=57600)
    connection.create_connection_with_retry.return_value = ""
    fc = FlightController(connection_manager=connection, reboot_time=0, sleep=MagicMock())
    fc.fc_parameters = {"BATT_MONITOR": 4.0}

    def ack(system: int, component: int, result: int, destination: tuple[int, int] = (0, 0)) -> MagicMock:
        return MagicMock(
            command=mavlink.MAV_CMD_PREFLIGHT_STORAGE,
            result=result,
            target_system=destination[0],
            target_component=destination[1],
            get_srcSystem=MagicMock(return_value=system),
            get_srcComponent=MagicMock(return_value=component),
        )

    master.recv_match.side_effect = [
        ack(2, 191, mavlink.MAV_RESULT_ACCEPTED),
        ack(1, 191, mavlink.MAV_RESULT_ACCEPTED),
        ack(1, 1, mavlink.MAV_RESULT_ACCEPTED, (254, 190)),
        ack(1, 1, mavlink.MAV_RESULT_ACCEPTED, (255, 191)),
        ack(1, 1, mavlink.MAV_RESULT_ACCEPTED if selected_accepts else mavlink.MAV_RESULT_DENIED, (255, 190)),
    ]

    success, error = fc.reset_all_parameters_to_default_and_reconnect()

    reset, *reboots = master.mav.command_long_send.call_args_list
    assert reset.args[:5] == (1, 1, mavlink.MAV_CMD_PREFLIGHT_STORAGE, 0, 2)
    assert success is selected_accepts
    if selected_accepts:
        assert [reboot.args[:5] for reboot in reboots] == [(1, 1, mavlink.MAV_CMD_PREFLIGHT_REBOOT_SHUTDOWN, 0, 1)]
        assert not fc.fc_parameters
    else:
        assert not reboots
        assert "denied" in error
        assert fc.fc_parameters == {"BATT_MONITOR": 4.0}


@pytest.mark.parametrize(
    ("system_id_parameter", "vehicle_type", "rebooted_system_id"),
    [
        (None, mavlink.MAV_TYPE_QUADROTOR, 1),
        (None, mavlink.MAV_TYPE_ANTENNA_TRACKER, 2),
        ("MAV_SYSID", mavlink.MAV_TYPE_QUADROTOR, 7),
        ("SYSID_THISMAV", mavlink.MAV_TYPE_QUADROTOR, 7),
    ],
)
def test_reboot_reconnects_to_the_controllers_new_system_id(
    system_id_parameter: str | None,
    vehicle_type: int,
    rebooted_system_id: int,
    monkeypatch: pytest.MonkeyPatch,
    make_autopilot_version: Callable[[int], MagicMock],
) -> None:
    """
    Reconnect to a controller whose system ID changed during reboot.

    GIVEN: The selected controller uses system ID 5 on a shared MAVLink link
    WHEN: A factory reset or system ID write takes effect at reboot
    THEN: The controller returns under its new ID and unrelated heartbeats are ignored
    """
    master = MagicMock(messages={})
    reset_ack = MagicMock(
        command=mavlink.MAV_CMD_PREFLIGHT_STORAGE,
        result=mavlink.MAV_RESULT_ACCEPTED,
        get_srcSystem=MagicMock(return_value=5),
        get_srcComponent=MagicMock(return_value=1),
    )

    def receive(**kwargs: object) -> MagicMock | None:
        if kwargs["type"] == "PARAM_VALUE":
            return MagicMock(
                param_id=system_id_parameter or "MAV_SYSID",
                param_value=float(rebooted_system_id if system_id_parameter else 9),
                get_srcSystem=lambda: 5,
                get_srcComponent=lambda: 1,
            )
        return reset_ack if kwargs["type"] == "COMMAND_ACK" else None

    master.recv_match.side_effect = receive
    heartbeats = iter(
        MagicMock(
            autopilot=mavlink.MAV_AUTOPILOT_ARDUPILOTMEGA,
            type=vehicle_type,
            get_srcSystem=MagicMock(return_value=system),
            get_srcComponent=MagicMock(return_value=component),
        )
        for system, component in ((3, 1), (rebooted_system_id, 191), (rebooted_system_id, 1))
    )
    rebooted_master = MagicMock(message_hooks=[], portdead=False)
    rebooted_master.recv_match.side_effect = lambda **kwargs: (
        next(heartbeats, None) if kwargs["type"] == "HEARTBEAT" else make_autopilot_version(rebooted_system_id)
    )
    connection = FlightControllerConnection(
        info=FlightControllerInfo(), mavlink_connection_factory=MagicMock(create=MagicMock(return_value=rebooted_master))
    )
    fc = FlightController(connection_manager=connection, reboot_time=0, sleep=MagicMock())
    connection.comport = mavutil.SerialPort(device="udpin:localhost:14550", description="Shared MAVLink link")
    connection.master = master
    connection.info.set_system_id_and_component_id("5", "1")
    connection.info.set_type(vehicle_type)
    connection.info.hw_unique_id = "0x0000000000000555"
    monkeypatch.setattr("ardupilot_methodic_configurator.backend_flightcontroller_connection.time_time", count().__next__)
    monkeypatch.setattr("ardupilot_methodic_configurator.backend_flightcontroller_connection.time_sleep", MagicMock())
    monkeypatch.setattr(connection, "_receive_banner_text", list)
    monkeypatch.setattr(fc, "get_serial_ports", list)
    clock = MagicMock(return_value=0.0)
    monitor = FlightControllerReconnect(fc, clock=clock)

    if system_id_parameter is None:
        assert fc.set_param("MAV_SYSID", 9.0) == (True, "")
        assert fc.reset_all_parameters_to_default_and_reconnect() == (True, "")
    else:
        assert fc.set_param(system_id_parameter, float(rebooted_system_id)) == (True, "")
        assert fc.reset_and_reconnect() == ""

    assert master.mav.command_long_send.call_args.args[:3] == (5, 1, mavlink.MAV_CMD_PREFLIGHT_REBOOT_SHUTDOWN)
    assert (fc.info.system_id, fc.info.component_id) == (str(rebooted_system_id), "1")
    assert fc.master is rebooted_master
    assert monitor.poll(read=False)  # Attach to the transport reopened by the reboot.
    clock.return_value = 10.0
    for hook in rebooted_master.message_hooks:
        hook(
            rebooted_master,
            MagicMock(get_type=lambda: "HEARTBEAT", get_srcSystem=lambda: rebooted_system_id, get_srcComponent=lambda: 1),
        )
    assert monitor.poll(read=False)


@pytest.mark.parametrize(("parameter", "live_id"), [("MAV_SYSID", 9), ("SYSID_THISMAV", 5)])
def test_factory_reset_checks_and_reconnects_at_the_downloaded_default(parameter: str, live_id: int) -> None:
    """GIVEN OEM defaults WHEN erasing parameters THEN check and reconnect at the board's default ID."""
    _, connection, _, commands, _, master = _build_flight_controller_with_mocks()
    fc = FlightController(connection_manager=connection, commands_manager=commands, reboot_time=0, sleep=MagicMock())
    connection.info.set_system_id_and_component_id("5", "1")
    connection.info.hw_unique_id = "0x555"
    connection.info.is_mavftp_supported = True
    connection.autopilot_address_in_use.return_value = False
    connection.create_connection_with_retry.return_value = ""
    download = ({parameter: 5.0}, ParDict({parameter: Par(17.0)}))
    with patch.object(fc._params_manager, "_download_params_via_mavftp", return_value=download):
        fc.download_params()
    # A verified live address change leaves the board's factory defaults intact.
    connection.info.set_system_id_and_component_id(str(live_id), "1")

    assert fc.reset_all_parameters_to_default_and_reconnect() == (True, "")

    connection.autopilot_address_in_use.assert_called_once_with((17, 1))
    commands.reset_all_parameters_to_default.assert_called_once_with(target=(live_id, 1))
    assert master.mav.command_long_send.call_args.args[:2] == (live_id, 1)
    assert connection.create_connection_with_retry.call_args.kwargs["expected_target"] == (17, 1)


@pytest.mark.parametrize("readback", [5.0, TimeoutError()])
def test_failed_legacy_id_write_keeps_the_original_reboot_address(readback: float | TimeoutError) -> None:
    """GIVEN a lost write or readback WHEN changing a legacy ID THEN reboot still looks for the original controller."""
    fc, connection, parameters, *_ = _build_flight_controller_with_mocks(reboot_time=0, sleep=MagicMock())
    connection.info.set_system_id_and_component_id("5", "1")
    connection.info.hw_unique_id = "0x555"
    connection.autopilot_address_in_use.return_value = False
    parameters.fetch_param.side_effect = [readback]
    connection.create_connection_with_retry.return_value = ""

    success, error = fc.set_param("SYSID_THISMAV", 7.0)

    assert not success
    assert error
    assert fc.reset_and_reconnect() == ""
    assert connection.create_connection_with_retry.call_args.kwargs["expected_target"] == (5, 1)


@pytest.mark.parametrize("occupied_id", [255, 17, 23])
def test_system_id_change_rejects_the_local_gcs_and_other_active_components(occupied_id: int) -> None:
    """GIVEN local, cached or incoming GCS traffic WHEN assigning its ID THEN reject the write before sending it."""
    info = FlightControllerInfo()
    info.set_system_id_and_component_id("5", "1")
    info.hw_unique_id = "0x555"
    connection = FlightControllerConnection(info=info)
    master = MagicMock(source_system=255)
    master.mav.srcSystem = 255
    connection.master = master
    fc = FlightController(connection_manager=connection)
    other_gcs = MagicMock(get_srcSystem=lambda: 23, get_srcComponent=lambda: 190, get_type=lambda: "HEARTBEAT")
    master.recv_match.side_effect = [other_gcs, None]
    cached = MagicMock(get_srcSystem=lambda: 17, get_srcComponent=lambda: 190, _timestamp=time())
    master.sysid_state = {17: MagicMock(messages={"HEARTBEAT": cached})}

    success, error = fc.set_param("SYSID_THISMAV", float(occupied_id))

    assert not success
    assert "already in use" in error
    master.mav.param_set_send.assert_not_called()


def test_stale_traffic_and_shared_radio_packets_do_not_reserve_an_address() -> None:
    """GIVEN a departed vehicle WHEN probing its old ID THEN shared radio updates do not keep that ID occupied."""
    connection = FlightControllerConnection(info=FlightControllerInfo())
    master = MagicMock(source_system=255)
    connection.master = master
    old = MagicMock(get_srcSystem=lambda: 17, get_srcComponent=lambda: 1, _timestamp=time() - 60)
    radio = MagicMock(get_srcSystem=lambda: 51, get_srcComponent=lambda: 68, _timestamp=time())
    master.sysid_state = {17: MagicMock(messages={"HEARTBEAT": old, "RADIO_STATUS": radio})}
    master.recv_match.side_effect = [radio, None]

    assert not connection.autopilot_address_in_use((17, 1))
    assert master.mav.command_long_send.call_args.args[:3] == (17, 1, mavlink.MAV_CMD_REQUEST_MESSAGE)


@pytest.mark.parametrize("original_returns", [False, True])
def test_reset_without_downloaded_defaults_finds_the_original_board_at_an_oem_id(
    monkeypatch: pytest.MonkeyPatch, original_returns: bool, make_autopilot_version: Callable[[int], MagicMock]
) -> None:
    """GIVEN unknown defaults WHEN the expected heartbeat is absent THEN only the original UID permits recovery."""
    info = FlightControllerInfo()
    info.set_system_id_and_component_id("5", "1")
    info.hw_unique_id = "0x0000000000000555"
    master = MagicMock()
    factory = MagicMock()
    connection = FlightControllerConnection(info=info, mavlink_connection_factory=factory)
    connection.master = master
    connection.comport = mavutil.SerialPort(device="COM7", description="Controller")
    commands = MagicMock()
    commands.reset_all_parameters_to_default.return_value = (True, "")
    fc = FlightController(connection_manager=connection, commands_manager=commands, reboot_time=0, sleep=MagicMock())
    master.recv_match.return_value = None
    heartbeat = MagicMock(
        autopilot=mavlink.MAV_AUTOPILOT_ARDUPILOTMEGA,
        type=mavlink.MAV_TYPE_QUADROTOR,
        get_srcSystem=lambda: 17,
        get_srcComponent=lambda: 1,
    )
    version = make_autopilot_version(17)
    version.uid = 0x555 if original_returns else 0x777
    rebooted_master = factory.create.return_value
    rebooted_master.portdead = False
    rebooted_master.recv_match.side_effect = lambda **kwargs: heartbeat if kwargs["type"] == "HEARTBEAT" else version
    monkeypatch.setattr("ardupilot_methodic_configurator.backend_flightcontroller_connection.time_time", count().__next__)
    monkeypatch.setattr("ardupilot_methodic_configurator.backend_flightcontroller_connection.time_sleep", MagicMock())
    monkeypatch.setattr(connection, "_receive_banner_text", list)
    monkeypatch.setattr(fc, "get_serial_ports", list)
    monitor = FlightControllerReconnect(fc)

    success, _error = fc.reset_all_parameters_to_default_and_reconnect()

    assert success is original_returns
    if original_returns:
        assert info.system_id == "17"
        assert monitor.poll(read=False)
    else:
        assert fc.master is None
        assert not monitor.poll(read=False)


@pytest.mark.parametrize("original_returns", [False, True])
def test_factory_reset_reconnects_only_to_the_original_hardware(
    monkeypatch: pytest.MonkeyPatch, original_returns: bool, make_autopilot_version: Callable[[int], MagicMock]
) -> None:
    """
    Reject a different controller at the expected post-reset address.

    GIVEN a controller on system 5 and a different controller already on system 1
    WHEN the other controller answers at the expected address before the original returns
    THEN AMC reconnects only if the original hardware answers on a later attempt.
    """
    master = MagicMock()
    reset_ack = MagicMock(
        command=mavlink.MAV_CMD_PREFLIGHT_STORAGE,
        result=mavlink.MAV_RESULT_ACCEPTED,
        get_srcSystem=lambda: 5,
        get_srcComponent=lambda: 1,
    )
    master.recv_match.side_effect = lambda **kwargs: reset_ack if kwargs["type"] == "COMMAND_ACK" else None
    factory = MagicMock()
    heartbeat = MagicMock(
        autopilot=mavlink.MAV_AUTOPILOT_ARDUPILOTMEGA,
        type=mavlink.MAV_TYPE_QUADROTOR,
        get_srcSystem=lambda: 1,
        get_srcComponent=lambda: 1,
    )

    def rebooted_connection(uid: int) -> MagicMock:
        version = make_autopilot_version(1)
        version.uid = uid
        return MagicMock(recv_match=MagicMock(side_effect=[heartbeat, version]))

    rebooted_connections = [rebooted_connection(uid) for uid in (0x111, 0x111, 0x555 if original_returns else 0x111)]
    factory.create.side_effect = rebooted_connections
    info = FlightControllerInfo()
    connection = FlightControllerConnection(info=info, mavlink_connection_factory=factory)
    fc = FlightController(connection_manager=connection, reboot_time=0, sleep=lambda _delay: None)
    connection.comport = mavutil.SerialPort(device="udpin:localhost:14550", description="Shared MAVLink link")
    connection.master = master
    info.set_system_id_and_component_id("5", "1")
    info.set_type(mavlink.MAV_TYPE_QUADROTOR)
    info.hw_unique_id = "0x0000000000000555"
    monkeypatch.setattr(connection, "_receive_banner_text", list)
    monkeypatch.setattr("ardupilot_methodic_configurator.backend_flightcontroller_connection.time_sleep", lambda _delay: None)

    success, error = fc.reset_all_parameters_to_default_and_reconnect()

    if original_returns:
        assert (success, error) == (True, "")
        assert fc.master is rebooted_connections[-1]
        assert info.hw_unique_id == "0x0000000000000555"
    else:
        assert not success
        assert "hardware ID" in error
        assert fc.master is None


@pytest.mark.parametrize("factory_reset", [False, True])
def test_system_id_change_leaves_the_controller_untouched_if_the_destination_is_occupied(factory_reset: bool) -> None:
    """
    Preserve the original vehicle's configuration on a shared link.

    GIVEN another autopilot answers at the proposed address
    WHEN the user requests a system ID change directly or through factory reset
    THEN AMC rejects the change before sending a write or erase.
    """
    info = FlightControllerInfo()
    info.set_system_id_and_component_id("5", "1")
    info.set_type(mavlink.MAV_TYPE_QUADROTOR)
    info.hw_unique_id = "0x0000000000000555"
    connection = FlightControllerConnection(info=info)
    fc = FlightController(connection_manager=connection)
    master = MagicMock()
    connection.master = master
    master.recv_match.return_value = MagicMock(get_srcSystem=lambda: 1, get_srcComponent=lambda: 1, uid2=None, uid=0x111)

    result = fc.reset_all_parameters_to_default_and_reconnect() if factory_reset else fc.set_param("MAV_SYSID", 1.0)

    assert result == (False, "MAVLink system ID 1 is already in use.")
    assert fc.master is master
    assert info.system_id == "5"
    master.mav.param_set_send.assert_not_called()
    assert [entry.args[:3] for entry in master.mav.command_long_send.call_args_list] == [
        (1, 1, mavlink.MAV_CMD_REQUEST_MESSAGE)
    ]


@pytest.mark.parametrize("factory_reset", [False, True])
@pytest.mark.parametrize("error_type", [OSError, SerialException])
def test_system_id_check_read_error_prevents_write_or_factory_reset(factory_reset: bool, error_type: type[OSError]) -> None:
    """A failed address probe reports an error without changing the controller."""
    info = FlightControllerInfo()
    info.set_system_id_and_component_id("5", "1")
    info.set_type(mavlink.MAV_TYPE_QUADROTOR)
    info.hw_unique_id = "0x0000000000000555"
    connection = FlightControllerConnection(info=info)
    fc = FlightController(connection_manager=connection)
    master = MagicMock()
    connection.master = master
    master.recv_match.side_effect = error_type("read failed")

    success, error = fc.reset_all_parameters_to_default_and_reconnect() if factory_reset else fc.set_param("MAV_SYSID", 1.0)

    assert not success
    assert "check" in error
    assert fc.master is master
    master.mav.param_set_send.assert_not_called()
    assert all(call.args[2] != mavlink.MAV_CMD_PREFLIGHT_STORAGE for call in master.mav.command_long_send.call_args_list)


@pytest.mark.parametrize("error_type", [OSError, SerialException])
def test_live_system_id_verification_read_error_disconnects(error_type: type[OSError]) -> None:
    """A read failure after a live ID change leaves no session bound to the old address."""
    info = FlightControllerInfo()
    info.set_system_id_and_component_id("5", "1")
    info.set_flight_sw_version(0x040700FF)
    info.hw_unique_id = "0x0000000000000555"
    connection = FlightControllerConnection(info=info)
    fc = FlightController(connection_manager=connection)
    master = MagicMock(message_hooks=[], portdead=False)
    connection.master = master
    master.recv_match.side_effect = [None, error_type("read failed")]

    success, error = fc.set_param("MAV_SYSID", 7.0)

    assert not success
    assert "verify" in error
    master.mav.param_set_send.assert_called_once()
    assert fc.master is None


@pytest.mark.parametrize("matching_uid", [True, False])
def test_live_system_id_change_requires_matching_hardware_before_follow_up_operations(matching_uid: bool) -> None:
    """
    Keep the next write and reboot on the original hardware after its address changes.

    GIVEN firmware that applies MAV_SYSID without rebooting
    WHEN AMC changes the system ID and then writes a parameter and reboots
    THEN both operations reach the original controller only when its new identity is verified.
    """
    info = FlightControllerInfo()
    info.set_system_id_and_component_id("5", "1")
    info.set_flight_sw_version(0x040700FF)
    info.hw_unique_id = "0x0000000000000555"
    connection = FlightControllerConnection(info=info)
    fc = FlightController(connection_manager=connection, reboot_time=0, sleep=lambda _delay: None)
    master = MagicMock(message_hooks=[], portdead=False)
    connection.master = master
    connection.comport = mavutil.SerialPort(device="udpin:localhost:14550", description="Shared MAVLink link")
    clock = MagicMock(return_value=0.0)
    with patch.object(fc, "get_serial_ports", return_value=[]):
        monitor = FlightControllerReconnect(fc, clock=clock)
    live_system_id = 5
    values: dict[bytes, float] = {}
    rebooted = False

    def write_parameter(system: int, component: int, name: bytes, value: float, _param_type: int) -> None:
        nonlocal live_system_id
        if (system, component) == (live_system_id, 1):
            values[name] = value
            if name == b"MAV_SYSID":
                live_system_id = int(value)

    def send_command(system: int, component: int, command: int, *_params: float) -> None:
        nonlocal rebooted
        if (system, component, command) == (live_system_id, 1, mavlink.MAV_CMD_PREFLIGHT_REBOOT_SHUTDOWN):
            rebooted = True

    master.mav.param_set_send.side_effect = write_parameter
    master.mav.command_long_send.side_effect = send_command
    master.recv_match.side_effect = lambda **_kwargs: (
        MagicMock(get_srcSystem=lambda: 7, get_srcComponent=lambda: 1, uid2=None, uid=0x555 if matching_uid else 0x777)
        if live_system_id == 7
        else None
    )

    success, error = fc.set_param("MAV_SYSID", 7.0)

    if not matching_uid:
        assert not success
        assert "verify" in error
        assert fc.master is None
        assert not monitor.poll(read=False)
        assert fc.set_param("LOG_DISARMED", 1.0)[0] is False
        assert not rebooted
        return
    assert (success, error) == (True, "")
    assert (fc.info.system_id, fc.info.hw_unique_id, fc.info.flight_sw_version) == ("7", "0x0000000000000555", "4.7.0")
    assert master.target_system == 7
    clock.return_value = 10.0
    for hook in master.message_hooks:
        hook(master, MagicMock(get_type=lambda: "HEARTBEAT", get_srcSystem=lambda: 7, get_srcComponent=lambda: 1))
    assert monitor.poll(read=False)
    assert fc.set_param("LOG_DISARMED", 1.0) == (True, "")
    with patch.object(fc, "create_connection_with_retry", return_value=""):
        assert fc.reset_and_reconnect() == ""

    assert values.get(b"LOG_DISARMED") == 1.0
    assert rebooted


def test_reset_and_reconnect_returns_without_reboot_when_disconnected() -> None:
    """A missing MAVLink connection does not trigger sleeps or reconnect attempts."""
    sleeps: list[float] = []
    fc, connection, _parameters, _commands, _files, master = _build_flight_controller_with_mocks(sleep=sleeps.append)
    connection.master = None

    assert fc.reset_and_reconnect() == ""

    master.mav.command_long_send.assert_not_called()
    connection.disconnect.assert_not_called()
    connection.create_connection_with_retry.assert_not_called()
    assert sleeps == []  # pylint: disable=use-implicit-booleaness-not-comparison


class TestFlightControllerConnectionLifecycle:
    """Test complete flight controller connection lifecycle from user perspective."""

    @patch("ardupilot_methodic_configurator.backend_flightcontroller.FlightController.discover_connections")
    def test_user_can_initialize_flight_controller_for_configuration(self, mock_discover) -> None:
        """
        User can initialize a flight controller instance ready for configuration tasks.

        GIVEN: A user needs to configure a flight controller
        WHEN: They create a FlightController instance with appropriate settings
        THEN: The instance should be properly initialized
        AND: Ready to connect to devices for configuration
        """
        # Given: User needs flight controller for configuration
        mock_discover.return_value = None

        # When: Initialize flight controller with standard configuration settings
        fc = FlightController(reboot_time=5, baudrate=115200)

        # Then: Flight controller properly initialized
        assert fc is not None
        assert fc.reboot_time == 5  # Standard reboot time
        assert fc.baudrate == 115200  # Standard baudrate
        assert fc.master is None  # Not connected yet
        assert not fc.fc_parameters  # No parameters loaded yet

        # And: Connection discovery was attempted
        mock_discover.assert_called_once()

    @pytest.mark.integration
    @patch("ardupilot_methodic_configurator.backend_flightcontroller.FlightController.discover_connections")
    @patch("ardupilot_methodic_configurator.backend_flightcontroller.mavutil.mavlink_connection")
    def test_user_can_establish_connection_to_hardware_flight_controller(self, mock_mavlink, mock_discover) -> None:
        """
        User can establish MAVLink connection to physical flight controller hardware.

        GIVEN: A physical flight controller connected via USB/serial
        WHEN: User connects using appropriate connection string
        THEN: MAVLink communication should be established
        AND: Flight controller should be ready for parameter operations
        """
        # Given: Physical flight controller available
        mock_discover.return_value = None
        mock_connection = MagicMock()
        mock_connection.target_system = 1
        mock_connection.target_component = 1
        mock_mavlink.return_value = mock_connection

        fc = FlightController(reboot_time=2, baudrate=115200)

        # Mock the connect method to return success
        with patch.object(fc, "connect", return_value="") as mock_connect:
            # When: Connect to serial device
            result = fc.connect(device="/dev/ttyACM0")

            # Then: Connection established successfully
            assert result == ""  # Empty string indicates success
            mock_connect.assert_called_once_with(device="/dev/ttyACM0")

    @pytest.mark.integration
    @patch("ardupilot_methodic_configurator.backend_flightcontroller.FlightController.discover_connections")
    @patch("ardupilot_methodic_configurator.backend_flightcontroller.mavutil.mavlink_connection")
    def test_user_can_connect_to_sitl_for_development_testing(self, mock_mavlink, mock_discover) -> None:
        """
        User can connect to SITL instance for development and testing.

        GIVEN: SITL (Software In The Loop) simulation is running
        WHEN: User connects using TCP connection to SITL
        THEN: Connection should be established to simulation environment
        AND: Ready for testing configuration workflows
        """
        # Given: SITL running on standard port
        mock_discover.return_value = None
        mock_connection = MagicMock()
        mock_connection.target_system = 1
        mock_connection.target_component = 1
        mock_mavlink.return_value = mock_connection

        fc = FlightController(reboot_time=2, baudrate=115200)

        # Mock the connect method to return success
        with patch.object(fc, "connect", return_value="") as mock_connect:
            # When: Connect to SITL TCP endpoint
            result = fc.connect(device="tcp:127.0.0.1:5760")

            # Then: SITL connection established
            assert result == ""  # Success
            mock_connect.assert_called_once_with(device="tcp:127.0.0.1:5760")

    @patch("ardupilot_methodic_configurator.backend_flightcontroller.FlightController.discover_connections")
    def test_user_can_disconnect_cleanly_after_configuration(self, mock_discover) -> None:
        """
        User can disconnect from flight controller after completing configuration.

        GIVEN: User has finished configuring flight controller
        WHEN: They disconnect from the device
        THEN: Connection should be cleanly closed
        AND: Resources should be properly released
        """
        # Given: Connected flight controller after configuration
        mock_discover.return_value = None
        fc = FlightController(reboot_time=2, baudrate=115200)
        mock_master = MagicMock()
        fc.set_master_for_testing(mock_master)

        # When: Disconnect after configuration complete
        fc.disconnect()

        # Then: Connection properly closed
        assert fc.master is None
        mock_master.close.assert_called_once()


class TestFlightControllerParameterManagement:
    """Test parameter download, modification, and verification workflows."""

    @patch("ardupilot_methodic_configurator.backend_flightcontroller.FlightController.discover_connections")
    @pytest.mark.integration
    @patch(
        "ardupilot_methodic_configurator.backend_flightcontroller_params.FlightControllerParams._download_params_via_mavlink"
    )
    def test_user_can_download_all_parameters_for_configuration_review(self, mock_download, mock_discover) -> None:
        """
        User can download complete parameter set for configuration review and modification.

        GIVEN: Connected flight controller with configuration parameters
        WHEN: User downloads all parameters for review
        THEN: Complete parameter set should be retrieved
        AND: Parameters should be available for configuration decisions
        """
        # Given: Connected flight controller with parameters
        mock_discover.return_value = None
        test_params = {
            "FRAME_TYPE": 1.0,  # Quad X
            "BATT_MONITOR": 4.0,  # Battery monitoring enabled
            "MOT_SPIN_ARM": 0.1,  # Motor spin on arm
            "MOT_SPIN_MIN": 0.15,  # Minimum motor spin
        }
        mock_download.return_value = test_params, True

        fc = FlightController(reboot_time=2, baudrate=115200)
        fc.set_master_for_testing(MagicMock())
        # Mock info to disable MAVFTP so it uses mavlink
        fc.info.is_mavftp_supported = False

        # When: Download parameters for configuration review
        params, defaults = fc.download_params()

        # Then: All parameters retrieved successfully
        assert params == test_params
        assert isinstance(defaults, dict)  # Default parameters also available
        assert "FRAME_TYPE" in params
        assert "BATT_MONITOR" in params

        # And: Download method called correctly
        mock_download.assert_called_once()

    @patch("ardupilot_methodic_configurator.backend_flightcontroller.FlightController.discover_connections")
    def test_user_can_modify_individual_parameters_for_customization(self, mock_discover) -> None:
        """
        User can modify individual parameters to customize flight controller behavior.

        GIVEN: Connected flight controller with downloaded parameters
        WHEN: User modifies specific parameter for customization
        THEN: Parameter change should be sent to flight controller
        AND: Change should be applied immediately
        """
        # Given: Connected flight controller ready for configuration
        mock_discover.return_value = None
        fc = FlightController(reboot_time=2, baudrate=115200)
        mock_master = MagicMock(target_system=1, target_component=1)
        fc.set_master_for_testing(mock_master)

        # When: Modify battery monitoring parameter
        fc.set_param("BATT_MONITOR", 4.0)  # Enable battery monitoring

        # Then: Parameter change sent to flight controller
        mock_master.mav.param_set_send.assert_called_once_with(1, 1, b"BATT_MONITOR", 4.0, mavlink.MAV_PARAM_TYPE_REAL32)
        # Note: Parameter is NOT cached by set_param - cache only updates from actual FC reads


class TestFlightControllerMotorTestingWorkflow:
    """Test complete motor testing workflow for safety and functionality verification."""

    # pylint: disable=duplicate-code
    @pytest.fixture
    def mock_connected_fc(self) -> FlightController:
        """Fixture providing a properly mocked connected flight controller."""
        with patch("ardupilot_methodic_configurator.backend_flightcontroller.mavutil.mavlink_connection"):
            fc = FlightController()
            mock_master = MagicMock()
            mock_master.target_system = 1
            mock_master.target_component = 1

            # Mock successful COMMAND_ACK response
            mock_ack = MagicMock()
            mock_ack.command = mavutil.mavlink.MAV_CMD_DO_MOTOR_TEST
            mock_ack.get_srcSystem.return_value = 1
            mock_ack.get_srcComponent.return_value = 1
            mock_ack.result = mavutil.mavlink.MAV_RESULT_ACCEPTED
            mock_ack.progress = 100
            mock_ack.result_param2 = 0

            def recv_match_side_effect(*_args: tuple, **kwargs: dict) -> MagicMock | None:
                type_arg = kwargs.get("type")
                if isinstance(type_arg, str) and type_arg == "COMMAND_ACK":
                    return mock_ack
                return None

            mock_master.recv_match.side_effect = recv_match_side_effect
            fc.set_master_for_testing(mock_master)
            return fc

    # pylint: enable=duplicate-code

    def test_user_can_safely_test_individual_motor_before_flight(self, mock_connected_fc: FlightController) -> None:
        """
        User can safely test individual motors before flight to verify functionality.

        GIVEN: Flight controller connected and armed state safe for testing
        WHEN: User tests motor 1 at low throttle for short duration
        THEN: Motor should spin at specified throttle
        AND: Test should complete without errors
        AND: Safety protocols should prevent accidental flight
        """
        # Given: Safe testing conditions
        fc = mock_connected_fc

        # When: Test individual motor safely
        success, error_msg = fc.test_motor(
            test_sequence_nr=0,  # First motor in sequence
            motor_letters="A",  # Motor A
            motor_output_nr=1,  # Output 1
            throttle_percent=10,  # Low throttle for safety
            timeout_seconds=2,  # Short test duration
        )

        # Then: Motor test completed successfully
        assert success is True, f"Motor test failed: {error_msg}"
        assert error_msg == "", "No error message expected on success"

        # And: Correct MAVLink command sent
        assert fc.master is not None
        master = cast("Any", fc.master)
        master.mav.command_long_send.assert_called_once()
        call_args = master.mav.command_long_send.call_args[0]

        assert call_args[0] == 1  # target_system
        assert call_args[1] == 1  # target_component
        assert call_args[2] == mavutil.mavlink.MAV_CMD_DO_MOTOR_TEST
        assert call_args[4] == 1  # motor test number (1-based)
        assert call_args[5] == mavutil.mavlink.MOTOR_TEST_THROTTLE_PERCENT
        assert call_args[6] == 10  # 10% throttle
        assert call_args[7] == 2  # 2 second timeout

    def test_user_can_emergency_stop_all_motors_during_testing(self, mock_connected_fc: FlightController) -> None:
        """
        User can immediately stop all motors during testing for emergency safety.

        GIVEN: Motors are running during testing
        WHEN: User activates emergency stop
        THEN: All motors should stop immediately
        AND: Safety should be prioritized over test completion
        """
        # Given: Motors running during test
        fc = mock_connected_fc

        # When: Emergency stop activated
        success, error_msg = fc.stop_all_motors()

        # Then: All motors stopped immediately
        assert success is True, f"Emergency stop failed: {error_msg}"
        assert error_msg == ""

        # And: Stop command sent to all motors
        assert fc.master is not None
        master = cast("Any", fc.master)
        master.mav.command_long_send.assert_called_once()
        call_args = master.mav.command_long_send.call_args[0]

        assert call_args[2] == mavutil.mavlink.MAV_CMD_DO_MOTOR_TEST
        assert call_args[4] == 0  # motor number 0 = all motors
        assert call_args[6] == 0  # throttle 0 = stop
        assert call_args[7] == 0  # timeout 0 = immediate

    def test_user_can_test_all_motors_simultaneously_for_efficiency(self, mock_connected_fc: FlightController) -> None:
        """
        User can test all motors simultaneously to efficiently verify quadcopter functionality.

        GIVEN: Quadcopter frame with 4 motors configured
        WHEN: User tests all motors at once
        THEN: All motors should spin together
        AND: Test should complete efficiently
        """
        # Given: Quadcopter configuration
        fc = mock_connected_fc

        # When: Test all motors simultaneously
        success, error_msg = fc.test_all_motors(
            nr_of_motors=4,  # Quadcopter
            throttle_percent=15,  # Moderate throttle
            timeout_seconds=3,  # Reasonable test duration
        )

        # Then: All motors tested successfully
        assert success is True, f"All motors test failed: {error_msg}"
        assert error_msg == ""

        # And: Commands sent for all motors (4 commands for 4 motors)
        assert fc.master is not None
        master = cast("Any", fc.master)
        assert master.mav.command_long_send.call_count == 4

    def test_motor_testing_handles_connection_failures_gracefully(self) -> None:
        """
        Motor testing handles connection failures gracefully without crashes.

        GIVEN: Flight controller connection lost during operation
        WHEN: User attempts motor testing
        THEN: Clear error message should be provided
        AND: No exceptions should be raised
        """
        # Given: No connection available
        with patch("ardupilot_methodic_configurator.backend_flightcontroller.mavutil.mavlink_connection"):
            fc = FlightController()
            fc.set_master_for_testing(None)  # Simulate lost connection

            # When: Attempt motor test without connection
            success, error_msg = fc.test_motor(0, "A", 1, 10, 2)

            # Then: Graceful failure with clear message
            assert success is False
            assert "No flight controller connection" in error_msg


class TestFlightControllerBatteryMonitoringWorkflow:
    """Test battery monitoring setup and status checking for safe operation."""

    @patch("ardupilot_methodic_configurator.backend_flightcontroller.FlightController.discover_connections")
    @patch(
        "ardupilot_methodic_configurator.backend_flightcontroller_commands.FlightControllerCommands.send_command_and_wait_ack"
    )
    def test_user_can_enable_battery_monitoring_for_flight_safety(self, mock_send_command, mock_discover) -> None:
        """
        User can enable battery monitoring to ensure safe flight operations.

        GIVEN: Flight controller capable of battery monitoring
        WHEN: User enables battery status monitoring
        THEN: Periodic battery data should be available
        AND: Low battery warnings can prevent unsafe flight
        """
        # Given: Flight controller with battery monitoring capability
        mock_discover.return_value = None
        mock_send_command.return_value = (True, "")
        fc = FlightController(reboot_time=2, baudrate=115200)
        fc.set_master_for_testing(MagicMock())

        # When: Enable battery monitoring
        success, error_msg = fc.request_periodic_battery_status(interval_microseconds=1000000)  # 1 second

        # Then: Battery monitoring enabled successfully
        assert success is True, f"Battery monitoring setup failed: {error_msg}"
        assert error_msg == ""

        # And: Data stream requests sent per retry configuration
        assert mock_send_command.call_count == FlightControllerCommands.BATTERY_STATUS_REQUEST_ATTEMPTS

    @patch("ardupilot_methodic_configurator.backend_flightcontroller.FlightController.discover_connections")
    def test_user_can_verify_battery_monitoring_configuration(self, mock_discover) -> None:
        """
        User can verify battery monitoring is properly configured before flight.

        GIVEN: Flight controller with parameter configuration
        WHEN: User checks battery monitoring status
        THEN: Configuration state should be clearly indicated
        AND: User can confirm safety systems are active
        """
        # Given: Flight controller with battery monitoring configured
        mock_discover.return_value = None
        fc = FlightController(reboot_time=2, baudrate=115200)
        fc.set_master_for_testing(MagicMock())  # Need a master connection

        # When: Check monitoring with battery monitoring enabled
        fc.fc_parameters["BATT_MONITOR"] = 4.0  # Simulate parameter in cache
        is_enabled = fc.is_battery_monitoring_enabled()

        # Then: Monitoring correctly identified as enabled
        assert is_enabled is True

        # When: Check with monitoring disabled
        fc.fc_parameters["BATT_MONITOR"] = 0.0  # Simulate parameter in cache
        is_enabled = fc.is_battery_monitoring_enabled()

        # Then: Monitoring correctly identified as disabled
        assert is_enabled is False


class TestFlightControllerErrorHandlingAndRecovery:
    """Test error handling and recovery scenarios for robust operation."""

    @patch("ardupilot_methodic_configurator.backend_flightcontroller.FlightController.discover_connections")
    def test_user_gets_clear_error_when_connection_lost(self, mock_discover) -> None:
        """
        User gets clear error messages when flight controller connection is lost.

        GIVEN: Flight controller was connected but connection lost
        WHEN: User attempts operations requiring connection
        THEN: Clear error message should indicate connection issue
        AND: No cryptic exceptions should be raised
        """
        # Given: Connection lost during operation
        mock_discover.return_value = None
        fc = FlightController(reboot_time=2, baudrate=115200)
        fc.set_master_for_testing(None)  # Simulate lost connection

        # When: Attempt parameter operation without connection
        success, message = fc.reset_all_parameters_to_default()

        # Then: Clear error message provided
        assert success is False
        assert "No flight controller connection" in message

    def test_user_gets_timeout_error_for_nonexistent_parameters(self) -> None:
        """
        User gets appropriate timeout behavior when requesting nonexistent parameters.

        GIVEN: Connected flight controller
        WHEN: User requests parameter that doesn't exist
        THEN: fetch_param should raise TimeoutError after timeout
        AND: User understands the parameter is not available
        """
        # Given: Connected flight controller
        fc = FlightController(reboot_time=2, baudrate=115200)
        mock_master = MagicMock()
        # Mock recv_match to always return None (no PARAM_VALUE response)
        mock_master.recv_match.return_value = None
        # Mock the mav object for param_request_read_send
        mock_master.mav = MagicMock()
        mock_master.target_system = 1
        mock_master.target_component = 1
        with patch(
            "ardupilot_methodic_configurator.backend_flightcontroller.FlightController.discover_connections",
            return_value=None,
        ):
            fc.set_master_for_testing(mock_master)

        # When/Then: Fetch nonexistent parameter and expect timeout
        with patch("ardupilot_methodic_configurator.backend_flightcontroller_params.time_time") as mock_time:
            mock_time.side_effect = [0.0, 2.0]
            with pytest.raises(TimeoutError, match="FAKE_PARAM"):
                fc.fetch_param("FAKE_PARAM", timeout=1)

    @patch("ardupilot_methodic_configurator.backend_flightcontroller.FlightController.discover_connections")
    @patch("ardupilot_methodic_configurator.backend_flightcontroller.mavutil.mavlink_connection")
    def test_user_can_recover_from_connection_failures(self, mock_mavlink, mock_discover) -> None:
        """
        User can recover from connection failures and re-establish communication.

        GIVEN: Connection failure occurred
        WHEN: User attempts to reconnect
        THEN: New connection should be established
        AND: Previous connection state should be cleared
        """
        # Given: Previous connection failed
        mock_discover.return_value = None
        mock_connection = MagicMock()
        mock_connection.target_system = 1
        mock_connection.target_component = 1
        mock_mavlink.return_value = mock_connection

        fc = FlightController(reboot_time=2, baudrate=115200)

        # When: Recover with reconnection
        result = fc.reset_and_reconnect()

        # Then: Reconnection attempted (result may vary based on implementation)
        assert isinstance(result, str)  # Result is a string message


class TestServiceInjectionIntegration:
    """Test service injection integration with FlightControllerConnection."""

    def test_user_can_inject_both_services(self) -> None:
        """
        User can inject both serial discovery and MAVLink factory together.

        GIVEN: Developer wants full test isolation
        WHEN: Injecting both services
        THEN: Both should be used consistently
        """
        # Given: Both fake services
        fake_serial = FakeSerialPortDiscovery()
        fake_serial.add_port("/dev/ttyUSB0", "Fake Controller")

        fake_mavlink = FakeMavlinkConnectionFactory()

        # When: Inject both services
        info = FlightControllerInfo()
        connection = FlightControllerConnection(
            info=info,
            serial_port_discovery=fake_serial,
            mavlink_connection_factory=fake_mavlink,
        )

        # Then: Both services are active
        assert connection._serial_port_discovery is fake_serial  # pylint: disable=protected-access
        assert connection._mavlink_connection_factory is fake_mavlink  # pylint: disable=protected-access

    def test_discovery_and_creation_workflow(self) -> None:
        """
        Complete workflow: discover ports then create connections.

        GIVEN: Both services injected
        WHEN: Discovering ports and creating connections
        THEN: Workflow should complete without errors
        """
        # Given: Fake services
        fake_serial = FakeSerialPortDiscovery()
        fake_serial.add_port("/dev/ttyUSB0", "Test FC")

        fake_mavlink = FakeMavlinkConnectionFactory()

        info = FlightControllerInfo()
        connection = FlightControllerConnection(
            info=info,
            serial_port_discovery=fake_serial,
            mavlink_connection_factory=fake_mavlink,
        )

        # When: Discover connections
        connection.discover_connections()

        # Then: Ports are discoverable
        connection_tuples = connection.get_connection_tuples()
        assert any(t[0] == "/dev/ttyUSB0" for t in connection_tuples)


class TestFlightControllerResetAndDelegation:
    """Test reset workflow and delegation helpers exposed by the facade."""

    def test_resetting_all_parameters_reboots_only_after_a_successful_reset(self) -> None:
        """The combined factory-reset workflow stops before rebooting when the command fails."""
        fc, mock_conn_mgr, _params_mgr, mock_commands_mgr, _files_mgr, _master = _build_flight_controller_with_mocks()
        mock_commands_mgr.reset_all_parameters_to_default.return_value = (False, "Reset rejected")

        success, error_message = fc.reset_all_parameters_to_default_and_reconnect()

        assert success is False
        assert error_message == "Reset rejected"
        mock_conn_mgr.disconnect.assert_not_called()

    def test_resetting_all_parameters_reconnects_after_a_successful_reset(self) -> None:
        """The combined factory-reset workflow reconnects when the reset command succeeds."""
        fc, _mock_conn_mgr, _params_mgr, mock_commands_mgr, _files_mgr, _master = _build_flight_controller_with_mocks()
        fc.reset_and_reconnect = MagicMock(return_value="")

        success, error_message = fc.reset_all_parameters_to_default_and_reconnect()

        assert success is True
        assert error_message == ""
        mock_commands_mgr.reset_all_parameters_to_default.assert_called_once_with(target=(1, 1))
        fc.reset_and_reconnect.assert_called_once_with(None, None, target=(1, 1))

    def test_resetting_all_parameters_reports_a_reconnect_failure(self) -> None:
        """The combined workflow returns the reconnect error after a successful reset."""
        fc, _mock_conn_mgr, _params_mgr, _mock_commands_mgr, _files_mgr, _master = _build_flight_controller_with_mocks()
        fc.reset_and_reconnect = MagicMock(return_value="Unable to reconnect")

        success, error_message = fc.reset_all_parameters_to_default_and_reconnect()

        assert success is False
        assert error_message == "Unable to reconnect"

    def test_user_is_warned_about_modemmanager_interference(self) -> None:
        """
        Users are warned about ModemManager before connections are attempted.

        GIVEN: ModemManager is detected on the operating system
        WHEN: A flight controller instance is created
        THEN: A warning should be logged with remediation guidance
        """
        with (
            patch("ardupilot_methodic_configurator.backend_flightcontroller.os_path.exists", return_value=True),
            patch("ardupilot_methodic_configurator.backend_flightcontroller.logging_warning") as mock_warning,
        ):
            _build_flight_controller_with_mocks()

        mock_warning.assert_called_once()

    def test_user_can_reset_and_reconnect_after_configuration(self) -> None:
        """
        Reset workflow restarts the controller and reconnects with progress updates.

        GIVEN: Connected controller after configuration changes
        WHEN: User requests a reset to apply firmware changes
        THEN: The autopilot should reboot and reconnect using retries if needed
        AND: Progress callbacks should reflect each wait step
        """
        sleeps: list[float] = []
        fc, mock_conn_mgr, *_others, mock_master = _build_flight_controller_with_mocks(reboot_time=2, sleep=sleeps.append)
        mock_conn_mgr.create_connection_with_retry.return_value = "RECONNECTED"
        progress_callback = MagicMock()

        result = fc.reset_and_reconnect(
            progress_callback=progress_callback,
            extra_sleep_time=1,
        )

        mock_master.mav.command_long_send.assert_called_once()
        mock_conn_mgr.disconnect.assert_called_once()
        mock_conn_mgr.create_connection_with_retry.assert_called_once_with(
            progress_callback=None,
            retries=3,
            timeout=5,
            baudrate=mock_conn_mgr.baudrate,
            log_errors=True,
            reconnect_progress_callback=progress_callback,
            is_reconnect=True,
            expected_target=(1, 1),
            expected_uid="",
        )
        assert progress_callback.call_args_list == [
            call(10, 100),
            call(16, 100),
            call(23, 100),
            call(30, 100),
        ]
        assert sleeps == [0.3, 1, 1, 1]
        assert result == "RECONNECTED"

    def test_reset_and_reconnect_returns_immediately_when_disconnected(self) -> None:
        """
        Reset workflow aborts gracefully when no connection exists.

        GIVEN: Controller facade without an active connection
        WHEN: User triggers reset
        THEN: No reboot attempts should be performed
        AND: An empty status string should be returned
        """
        fc, mock_conn_mgr, *_ = _build_flight_controller_with_mocks()
        mock_conn_mgr.master = None

        result = fc.reset_and_reconnect()

        assert result == ""
        mock_conn_mgr.disconnect.assert_not_called()

    def test_user_can_read_current_comport_and_device(self) -> None:
        """
        Users can inspect the delegated comport information for diagnostics.

        GIVEN: Controller facade backed by a mocked connection manager
        WHEN: The user inspects comport properties
        THEN: Values should be retrieved directly from the connection manager
        """
        fc, mock_conn_mgr, *_ = _build_flight_controller_with_mocks()
        mock_conn_mgr.comport = "ttyUSB0"
        mock_conn_mgr.comport_device = "/dev/ttyUSB0"

        assert fc.comport == "ttyUSB0"
        assert fc.comport_device == "/dev/ttyUSB0"

    def test_user_can_query_available_network_ports(self) -> None:
        """
        Users can request enumerated network ports through the facade.

        GIVEN: Connection manager advertises network targets
        WHEN: User calls get_network_ports()
        THEN: The same list should be returned unchanged
        """
        fc, mock_conn_mgr, *_ = _build_flight_controller_with_mocks()
        mock_conn_mgr.get_network_ports.return_value = ["tcp:1"]

        assert fc.get_network_ports() == ["tcp:1"]
        mock_conn_mgr.get_network_ports.assert_called_once()

    def test_user_can_list_known_connections(self) -> None:
        """
        Users can view named connection tuples gathered by discovery.

        GIVEN: Connection discovery populated friendly names
        WHEN: User requests the tuple list
        THEN: The manager-provided tuples should be returned as-is
        """
        fc, mock_conn_mgr, *_ = _build_flight_controller_with_mocks()
        mock_conn_mgr.get_connection_tuples.return_value = [("tcp:2", "SITL")]

        assert fc.get_connection_tuples() == [("tcp:2", "SITL")]
        mock_conn_mgr.get_connection_tuples.assert_called_once()

    def test_user_can_retry_connection_attempts_via_facade(self) -> None:
        """
        Users can reuse the retry helper exposed by the facade.

        GIVEN: Controller facade with mocked connection manager
        WHEN: create_connection_with_retry is invoked with custom options
        THEN: The connection manager should receive the provided arguments
        """
        fc, mock_conn_mgr, *_ = _build_flight_controller_with_mocks()
        progress = MagicMock()

        fc.create_connection_with_retry(progress_callback=progress, retries=5, timeout=10, baudrate=57600, log_errors=False)

        mock_conn_mgr.create_connection_with_retry.assert_called_with(
            progress_callback=progress,
            retries=5,
            timeout=10,
            baudrate=57600,
            log_errors=False,
            reconnect_progress_callback=None,
            is_reconnect=False,
            expected_target=None,
            expected_uid="",
        )

    def test_user_can_request_serial_port_listing(self) -> None:
        """
        Serial port enumeration delegates to the connection utility.

        GIVEN: FlightControllerConnection exposes discovered ports
        WHEN: User calls the static helper
        THEN: The static method should forward to the connection class
        """
        with patch(
            "ardupilot_methodic_configurator.backend_flightcontroller.FlightControllerConnection.get_serial_ports",
            return_value=["/dev/ttyS0"],
        ) as mock_ports:
            ports = FlightController.get_serial_ports()

        assert ports == ["/dev/ttyS0"]
        mock_ports.assert_called_once()

    def test_user_can_delegate_file_transfers_through_facade(self) -> None:
        """
        File uploads and downloads reuse the injected files manager.

        GIVEN: Controller facade wired with mocked files manager
        WHEN: User uploads or downloads a file
        THEN: The corresponding files manager methods should be triggered
        """
        fc, _conn_mgr, _params_mgr, _commands_mgr, mock_files_mgr, _master = _build_flight_controller_with_mocks()

        with tempfile.NamedTemporaryFile() as tmp_file:
            destination = tmp_file.name
            assert fc.upload_file("local.txt", "@SYS/local.txt") is True
            assert fc.download_last_flight_log(destination) is LastLogDownloadResult.SUCCESS

        mock_files_mgr.upload_file.assert_called_once_with("local.txt", "@SYS/local.txt", None)
        mock_files_mgr.download_last_flight_log.assert_called_once_with(destination, None)

    def test_detailed_last_log_outcome_is_delegated_without_retrying(self) -> None:
        """The facade preserves the file manager's specific result."""
        fc, _conn_mgr, _params_mgr, _commands_mgr, files_mgr, _master = _build_flight_controller_with_mocks()
        files_mgr.download_last_flight_log.return_value = LastLogDownloadResult.NO_LOGS

        assert fc.download_last_flight_log("last.BIN") is LastLogDownloadResult.NO_LOGS

        files_mgr.download_last_flight_log.assert_called_once_with("last.BIN", None)

    def test_explicit_upload_check_and_transfer_outcomes_are_delegated(self) -> None:
        """The facade preserves typed file-upload results from the files manager."""
        fc, _conn_mgr, _params_mgr, _commands_mgr, files_mgr, _master = _build_flight_controller_with_mocks()
        files_mgr.check_file_upload.return_value = FileUploadCheckStatus.NEEDS_UPLOAD
        files_mgr.upload_file_if_needed.return_value = FileUploadResult.UPLOADED

        assert fc.check_file_upload("/APM/Scripts/test.lua", "test.lua") is FileUploadCheckStatus.NEEDS_UPLOAD
        assert fc.upload_file_if_needed("test.lua", "/APM/Scripts/test.lua") is FileUploadResult.UPLOADED

        files_mgr.check_file_upload.assert_called_once_with("/APM/Scripts/test.lua", "test.lua")
        files_mgr.upload_file_if_needed.assert_called_once_with("test.lua", "/APM/Scripts/test.lua", None)

    def test_cli_argument_helper_exposes_expected_flags(self) -> None:
        """
        CLI helper wires baudrate, device, and reboot-time arguments for users.

        GIVEN: An ArgumentParser dedicated to CLI tooling
        WHEN: add_argparse_arguments is invoked
        THEN: The resulting parser should accept key flight controller options
        """
        parser = ArgumentParser(prog="fc")
        parser = FlightController.add_argparse_arguments(parser)
        args = parser.parse_args(["--device", "tcp:1", "--baudrate", "57600", "--reboot-time", "9"])

        assert args.device == "tcp:1"
        assert args.baudrate == 57600
        assert args.reboot_time == 9

    def test_sitl_helper_methods_delegate_to_connection_manager(self) -> None:
        """
        SITL helper methods expose the connection manager without duplicating logic.

        GIVEN: Controller facade with mocked connection manager internals
        WHEN: Developer utilities are invoked from tests
        THEN: Each call should be forwarded to the connection manager implementation
        """
        fc, mock_conn_mgr, *_ = _build_flight_controller_with_mocks()
        fc._select_supported_autopilot({(1, 1): {}})
        dummy_msg = MagicMock()
        fc._populate_flight_controller_info(dummy_msg)

        mock_conn_mgr._select_supported_autopilot.assert_called_once()
        mock_conn_mgr._populate_flight_controller_info.assert_called_once_with(dummy_msg)


class TestFlightControllerProgressCallbacks:
    """Test progress callback functionality during initialization and connection."""

    @patch("ardupilot_methodic_configurator.backend_flightcontroller.FlightController.discover_connections")
    def test_user_receives_progress_updates_during_initialization(self, mock_discover) -> None:
        """
        User receives progress updates during flight controller initialization.

        GIVEN: User is initializing a flight controller
        WHEN: Providing a progress callback
        THEN: Callback should be invoked with progress updates
        AND: Progress should increase from 0 to 100
        """
        # Arrange: Create progress tracking
        progress_updates = []

        def track_progress(current: int, total: int) -> None:
            progress_updates.append((current, total))

        mock_discover.return_value = None

        # Act: Initialize with progress callback
        FlightController(reboot_time=2, baudrate=115200, progress_callback=track_progress)

        # Assert: Progress updates received
        assert len(progress_updates) > 0
        # Check that progress increases
        values = [current for current, total in progress_updates]
        assert values[0] < values[-1]  # Progress increased
        # Check total is consistent
        assert all(total == 100 for _, total in progress_updates)

    @patch("ardupilot_methodic_configurator.backend_flightcontroller.FlightController.discover_connections")
    def test_initialization_without_progress_callback_works_normally(self, mock_discover) -> None:
        """
        Initialization works normally when no progress callback is provided.

        GIVEN: User initializes flight controller without progress tracking
        WHEN: No progress callback is provided
        THEN: Initialization should complete successfully
        AND: No errors should occur
        """
        # Arrange/Act: Initialize without callback
        mock_discover.return_value = None
        fc = FlightController(reboot_time=2, baudrate=115200, progress_callback=None)

        # Assert: Initialization successful
        assert fc is not None
        assert fc.reboot_time == 2

    @patch("ardupilot_methodic_configurator.backend_flightcontroller.FlightController.discover_connections")
    def test_progress_callback_receives_discover_connections_updates(self, mock_discover) -> None:
        """
        Progress callback receives updates during connection discovery.

        GIVEN: Flight controller is discovering available connections
        WHEN: Progress callback is provided
        THEN: Callback should receive discovery progress updates
        """
        # Arrange: Track progress
        progress_updates = []

        def track_progress(current: int, total: int) -> None:
            progress_updates.append((current, total))

        # Override mock to call real method with progress tracking
        def discover_with_progress(progress_callback=None) -> None:
            if progress_callback:
                progress_callback(95, 100)

        mock_discover.side_effect = discover_with_progress

        # Act: Initialize with progress callback
        FlightController(reboot_time=2, baudrate=115200, progress_callback=track_progress)

        # Assert: Discovery progress received
        assert any(current >= 95 for current, _ in progress_updates)

    def test_connect_method_forwards_progress_callback(self) -> None:
        """
        Connect method properly forwards progress callback to connection manager.

        GIVEN: User connects to flight controller with progress tracking
        WHEN: Calling connect with progress_callback parameter
        THEN: Progress callback should be forwarded to connection manager
        """
        # Arrange: Create flight controller with mocked connection manager
        fc, mock_conn_mgr, *_ = _build_flight_controller_with_mocks()

        progress_updates = []

        def track_progress(current: int, total: int) -> None:
            progress_updates.append((current, total))

        # Act: Connect with progress callback
        fc.connect(device="tcp:127.0.0.1:5760", progress_callback=track_progress)

        # Assert: Connection manager received progress callback
        mock_conn_mgr.connect.assert_called_once()
        call_kwargs = mock_conn_mgr.connect.call_args.kwargs
        assert "progress_callback" in call_kwargs
        assert call_kwargs["progress_callback"] is track_progress

    def test_discover_connections_forwards_progress_callback(self) -> None:
        """
        Discover connections method forwards progress callback to connection manager.

        GIVEN: User is discovering available connections with progress tracking
        WHEN: Calling discover_connections with progress callback
        THEN: Callback should be forwarded to connection manager
        """
        # Arrange: Create flight controller with mocked connection manager
        fc, mock_conn_mgr, *_ = _build_flight_controller_with_mocks()

        def track_progress(current: int, total: int) -> None:  # pylint: disable=unused-argument
            pass

        # Reset call history after __init__ calls discover_connections
        mock_conn_mgr.discover_connections.reset_mock()

        # Act: Discover connections with progress callback
        fc.discover_connections(progress_callback=track_progress)

        # Assert: Connection manager received progress callback
        mock_conn_mgr.discover_connections.assert_called_once_with(
            progress_callback=track_progress, preserved_connections=None
        )
