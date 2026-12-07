#!/usr/bin/env python3

"""
Tests backend_mavftp.py file.

MAVLink File Transfer Protocol support test - https://mavlink.io/en/services/ftp.html

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2024-2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

import logging
import socket
import struct
import tempfile
import time
import unittest

# from unittest.mock import patch
from io import BytesIO, StringIO
from pathlib import Path
from threading import Event
from types import SimpleNamespace
from unittest.mock import Mock, patch

import pytest
from pymavlink import mavutil
from pymavlink.dialects.v20 import ardupilotmega as mavlink_v2

from ardupilot_methodic_configurator.backend_flightcontroller_factory_mavftp import create_mavftp_settings
from ardupilot_methodic_configurator.backend_flightcontroller_params import FlightControllerParams

# from ardupilot_methodic_configurator.backend_mavftp import FtpError
from ardupilot_methodic_configurator.backend_mavftp import (
    FTP_OP,
    MAVFTP,
    FtpError,
    MAVFTPReturn,
    MAVFTPSettings,
    OP_Ack,
    OP_BurstReadFile,
    OP_CreateFile,
    OP_ListDirectory,
    OP_Nack,
    OP_OpenFileRO,
    OP_ReadFile,
    OP_ResetSessions,
    OP_TerminateSession,
    OP_WriteFile,
    create_argument_parser,
)

PARAM_HEADER_STRUCT = struct.Struct("<HHH")
PARAM_MAGIC = 0x671B
PARAM_MAGIC_WITH_DEFAULTS = 0x671C

# pylint: disable=too-many-lines


class TestMAVFTPPayloadDecoding(unittest.TestCase):  # pylint: disable=too-many-public-methods
    """Test MAVFTP payload decoding."""

    def setUp(self) -> None:
        self.log_stream = StringIO()
        handler = logging.StreamHandler(self.log_stream)
        formatter = logging.Formatter("%(levelname)s: %(message)s")
        handler.setFormatter(formatter)
        logger = logging.getLogger()
        logger.addHandler(handler)
        logger.setLevel(logging.DEBUG)

        # Mock mavutil.mavlink_connection to simulate a connection
        self.mock_master = mavutil.mavlink_connection(device="udp:localhost:0", source_system=1)

        # Initialize MAVFTP instance for testing
        self.mav_ftp = MAVFTP(self.mock_master, target_system=1, target_component=1)

    def tearDown(self) -> None:
        self.log_stream.seek(0)
        self.log_stream.truncate(0)

    def test_logging(self) -> None:
        # Code that triggers logging
        logging.info("This is a test log message")

        # Flush and get log output
        log_output = self.log_stream.getvalue()

        # Assert to check if the expected log is in log_output
        assert "This is a test log message" in log_output

    def test_shutdown_cancels_an_active_reply_loop(self) -> None:
        """GIVEN an FTP download, WHEN shutdown is requested, THEN its staging file closes and reception terminates."""
        cancelled = Event()
        stream = BytesIO(b"partial parameters")
        self.mav_ftp.fh = stream
        self.mav_ftp.fh_owned = True
        self.mav_ftp.last_send_time = time.time()

        def receive(**_kwargs: object) -> None:
            cancelled.set()

        # Keep the real cancellation cleanup, mocking only transport reception
        # and the bounded termination handshake's receive loop.
        original = self.mav_ftp.process_ftp_reply

        def process(operation: str, **kwargs) -> MAVFTPReturn:
            if operation == "TerminateSession":
                return MAVFTPReturn(operation, FtpError.Success)
            return original(operation, **kwargs)

        with (
            patch.object(self.mav_ftp.master, "recv_match", side_effect=receive) as recv,
            patch.object(self.mav_ftp, "process_ftp_reply", side_effect=process),
            patch.object(self.mav_ftp, "cmd_cancel", wraps=self.mav_ftp.cmd_cancel) as cancel,
        ):
            result = self.mav_ftp.process_ftp_reply("getparams", timeout=120, cancellation_requested=cancelled.is_set)

        assert result.error_code == FtpError.Fail
        assert stream.closed
        assert self.mav_ftp.request_cancelled
        cancel.assert_called_once_with()
        recv.assert_called_once()

    def test_getparams_decode_failure_returns_ftp_error_instead_of_exiting(self) -> None:
        """A malformed packed parameter file must be reported without terminating the app."""
        self.mav_ftp.cmd_get = Mock()
        self.mav_ftp.cmd_get.side_effect = lambda _args, callback, **_kwargs: callback(BytesIO(b"bad"))

        result = self.mav_ftp.cmd_getparams(["values.param", "defaults.param"])

        assert result.error_code == FtpError.Fail

    def test_successful_callback_does_not_write_virtual_remote_path(self) -> None:
        """A callback consumes the download without creating a local remote-path file."""
        self.mav_ftp.fh = BytesIO(b"data")
        self.mav_ftp.filename = "param.pck?withdefaults=1"
        self.mav_ftp.op_start = 1.0
        self.mav_ftp.read_gaps = []
        self.mav_ftp.reached_eof = True
        self.mav_ftp.read_total = 4
        self.mav_ftp.requested_offset = 0
        self.mav_ftp.requested_size = 4
        self.mav_ftp.callback = lambda _file: MAVFTPReturn("GetParams", FtpError.Success)

        with patch("builtins.open", side_effect=AssertionError("callback data must not be published as a file")):
            assert self.mav_ftp._MAVFTP__check_read_finished()  # pylint: disable=protected-access

    def test_foreign_malformed_reply_is_not_reported_as_local_invalid_data(self) -> None:
        """Malformed foreign traffic is ignored so a following local reply succeeds."""
        foreign_packet = Mock()
        foreign_packet.get_type.return_value = "FILE_TRANSFER_PROTOCOL"
        foreign_packet.target_system = 2
        foreign_packet.target_component = 1
        foreign_packet.payload = b"malformed"
        local_packet = Mock()
        local_packet.get_type.return_value = "FILE_TRANSFER_PROTOCOL"
        local_packet.get_srcSystem.return_value = 1
        local_packet.get_srcComponent.return_value = 1
        local_packet.target_system = 1
        local_packet.target_component = 1
        self.mav_ftp.master.source_system = 1
        self.mav_ftp.master.source_component = 1
        self.mav_ftp.last_op = FTP_OP(
            seq=0,
            session=self.mav_ftp.session,
            opcode=OP_ResetSessions,
            size=0,
            req_opcode=0,
            burst_complete=0,
            offset=0,
            payload=None,
        )
        # pylint: disable=duplicate-code
        local_reply = FTP_OP(
            seq=1,
            session=self.mav_ftp.session,
            opcode=OP_Ack,
            size=0,
            req_opcode=OP_ResetSessions,
            burst_complete=0,
            offset=0,
            payload=None,
        )
        # pylint: enable=duplicate-code

        def parse_packet(packet: Mock) -> FTP_OP:
            if packet is foreign_packet:
                error = "malformed foreign packet"
                raise struct.error(error)
            return local_reply

        def receive_packet(packet: Mock) -> MAVFTPReturn:
            if packet is local_packet:
                self.mav_ftp.read_complete = True
            return MAVFTPReturn("mavlink_packet", FtpError.Success)

        with (
            patch.object(self.mav_ftp.master, "recv_match", side_effect=[foreign_packet, local_packet]),
            patch.object(self.mav_ftp, "_MAVFTP__op_parse", side_effect=parse_packet),
            patch.object(self.mav_ftp, "_MAVFTP__receive_packet", side_effect=receive_packet),
            patch.object(self.mav_ftp, "_MAVFTP__idle_task", return_value=False),
        ):
            result = self.mav_ftp.process_ftp_reply("get", timeout=1)

        assert result.error_code == FtpError.Success

    def test_wrong_vehicle_malformed_reply_is_not_reported_as_local_invalid_data(self) -> None:
        """Malformed traffic from another vehicle is ignored before FTP parsing."""
        foreign_packet = Mock()
        foreign_packet.get_type.return_value = "FILE_TRANSFER_PROTOCOL"
        foreign_packet.get_srcSystem.return_value = 2
        foreign_packet.get_srcComponent.return_value = 1
        foreign_packet.target_system = 1
        foreign_packet.target_component = 1
        foreign_packet.payload = b"malformed"
        local_packet = Mock()
        local_packet.get_type.return_value = "FILE_TRANSFER_PROTOCOL"
        local_packet.get_srcSystem.return_value = 1
        local_packet.get_srcComponent.return_value = 1
        local_packet.target_system = 1
        local_packet.target_component = 1
        self.mav_ftp.master.source_system = 1
        self.mav_ftp.master.source_component = 1
        self.mav_ftp.last_op = FTP_OP(
            seq=0,
            session=self.mav_ftp.session,
            opcode=OP_ResetSessions,
            size=0,
            req_opcode=0,
            burst_complete=0,
            offset=0,
            payload=None,
        )
        # pylint: disable=duplicate-code
        local_reply = FTP_OP(
            seq=1,
            session=self.mav_ftp.session,
            opcode=OP_Ack,
            size=0,
            req_opcode=OP_ResetSessions,
            burst_complete=0,
            offset=0,
            payload=None,
        )
        # pylint: enable=duplicate-code
        local_packet.payload = local_reply.pack()

        with (
            patch.object(
                self.mav_ftp.master,
                "recv_match",
                side_effect=[foreign_packet, local_packet],
            ),
            patch.object(self.mav_ftp, "_MAVFTP__idle_task", return_value=False),
        ):
            result = self.mav_ftp.process_ftp_reply("ResetSessions", timeout=1)

        assert result.error_code == FtpError.Success

    def test_delayed_wrong_vehicle_malformed_reply_is_not_reported_as_local_invalid_data(self) -> None:
        """The delayed receive path filters the vehicle before parsing payloads."""
        foreign_packet = Mock()
        foreign_packet.get_type.return_value = "FILE_TRANSFER_PROTOCOL"
        foreign_packet.get_srcSystem.return_value = 2
        foreign_packet.get_srcComponent.return_value = 1
        foreign_packet.target_system = 1
        foreign_packet.target_component = 1
        foreign_packet.payload = b"malformed"
        local_packet = Mock()
        local_packet.get_type.return_value = "FILE_TRANSFER_PROTOCOL"
        local_packet.get_srcSystem.return_value = 1
        local_packet.get_srcComponent.return_value = 1
        local_packet.target_system = 1
        local_packet.target_component = 1
        # pylint: disable=duplicate-code
        local_packet.payload = FTP_OP(
            seq=1,
            session=self.mav_ftp.session,
            opcode=OP_Ack,
            size=0,
            req_opcode=OP_ResetSessions,
            burst_complete=0,
            offset=0,
            payload=None,
        ).pack()
        # pylint: enable=duplicate-code
        self.mav_ftp.master.source_system = 1
        self.mav_ftp.master.source_component = 1
        self.mav_ftp.last_op = FTP_OP(
            seq=0,
            session=self.mav_ftp.session,
            opcode=OP_ResetSessions,
            size=0,
            req_opcode=0,
            burst_complete=0,
            offset=0,
            payload=None,
        )
        self.mav_ftp.ftp_settings.pkt_lag_rx = 1.0

        with (
            patch(
                "ardupilot_methodic_configurator.backend_mavftp.time.monotonic",
                side_effect=[0.0, 0.0, 0.0, 1.0],
            ),
            patch.object(
                self.mav_ftp.master,
                "recv_match",
                side_effect=[foreign_packet, local_packet, None],
            ),
            patch.object(self.mav_ftp, "_MAVFTP__idle_task", return_value=False),
        ):
            result = self.mav_ftp.process_ftp_reply("ResetSessions", timeout=1)

        assert result.error_code == FtpError.Success

    def test_one_reply_request_without_initial_retries_waits_for_idle_deadline(self) -> None:
        """Disabled retransmission waits for idle detection before reporting timeout."""
        self.mav_ftp.last_op = FTP_OP(
            seq=0,
            session=self.mav_ftp.session,
            opcode=OP_ListDirectory,
            size=0,
            req_opcode=0,
            burst_complete=0,
            offset=0,
            payload=None,
        )
        self.mav_ftp.last_op_time = 0.0
        self.mav_ftp.request_cancelled = False
        self.mav_ftp.ftp_settings.initial_retries = 0

        # Replace the backend's module binding rather than time.time itself.
        # Patching the shared time module also changes logging's clock, so
        # creating the timeout log record would consume another side effect.
        backend_clock = SimpleNamespace(time=Mock(side_effect=[2.0, 3.8]))
        with (
            patch("ardupilot_methodic_configurator.backend_mavftp.time", backend_clock),
            patch.object(self.mav_ftp, "_MAVFTP__terminate_session") as terminate,
        ):
            early_idle = self.mav_ftp._MAVFTP__idle_task()  # pylint: disable=protected-access
            assert early_idle is False
            assert self.mav_ftp.terminal_timeout is False

            idle = self.mav_ftp._MAVFTP__idle_task()  # pylint: disable=protected-access

        assert idle is False
        assert self.mav_ftp.terminal_timeout is True
        terminate.assert_not_called()
        assert self.mav_ftp.request_cancelled is True

    def test_mavlink2_ftp_request_avoids_exact_usb_packet_boundary(self) -> None:
        """A 37-byte upload/download path must not encode to a 64-byte MAVLink 2 frame."""
        path = "/APM/Scripts/copter-magfit-helper.lua"
        self.mock_master.WIRE_PROTOCOL_VERSION = "2.0"
        mav = mavlink_v2.MAVLink(None, srcSystem=250)
        captured: list[bytes] = []

        with patch.object(
            self.mav_ftp,
            "_MAVFTP__transmit_payload",
            side_effect=lambda payload, _writer=None: captured.append(bytes(payload)),
        ):
            for opcode in (OP_CreateFile, OP_OpenFileRO):
                self.mav_ftp._MAVFTP__send(  # pylint: disable=protected-access
                    FTP_OP(1, 0, opcode, len(path), 0, 0, 0, bytearray(path, "ascii"))
                )

        assert len(captured) == 2
        for payload in captured:
            frame = mav.file_transfer_protocol_encode(0, 1, 1, payload).pack(mav)
            assert len(frame) == 66
            assert payload[4:5] == bytes([len(path)])
            assert payload[12 : 12 + len(path)] == path.encode("ascii")
            assert payload[12 + len(path)] == 0
            assert payload[12 + len(path) + 1] == 1

    def test_mavlink2_adjacent_paths_and_mavlink1_remain_unmodified(self) -> None:
        """Unproblematic MAVLink 2 lengths and MAVLink 1 retain zero padding."""
        captured: list[bytes] = []
        paths = (
            ("2.0", "/APM/Scripts/copter-magfit-helpe.txt"),
            ("2.0", "/APM/Scripts/copter-magfit-helperx.txt"),
            ("1.0", "/APM/Scripts/copter-magfit-helper.txt"),
        )
        with patch.object(
            self.mav_ftp,
            "_MAVFTP__transmit_payload",
            side_effect=lambda payload, _writer=None: captured.append(bytes(payload)),
        ):
            for version, path in paths:
                self.mock_master.WIRE_PROTOCOL_VERSION = version
                self.mav_ftp._MAVFTP__send(  # pylint: disable=protected-access
                    FTP_OP(1, 0, OP_CreateFile, len(path), 0, 0, 0, bytearray(path, "ascii"))
                )

        for payload, (_, path) in zip(captured, paths, strict=True):
            assert payload[12 + len(path) :] == bytes(251 - 12 - len(path))

    def test_mavlink2_padding_does_not_land_on_another_usb_boundary(self) -> None:
        """Zero-tailed file data can push the padding marker onto a later USB boundary."""
        self.mock_master.WIRE_PROTOCOL_VERSION = "2.0"
        mav = mavlink_v2.MAVLink(None, srcSystem=250)
        for size in (99, 163, 227):
            with self.subTest(size=size):
                data = b"x" * 37 + bytes(size - 37)
                with patch.object(self.mav_ftp, "_MAVFTP__transmit_payload") as transmit:
                    self.mav_ftp._MAVFTP__send(  # pylint: disable=protected-access
                        FTP_OP(1, 0, OP_WriteFile, size, 0, 0, 0, bytearray(data))
                    )

                payload = bytes(transmit.call_args.args[0])
                frame = mav.file_transfer_protocol_encode(0, 1, 1, payload).pack(mav)
                assert len(frame) % 64 != 0
                assert payload[4] == size
                assert payload[12 : 12 + size] == data
                assert payload[12 + size] == 0

    def test_read_renews_deadline_when_idle_flush_accepts_delayed_reply(self) -> None:
        """A delayed reply accepted by idle_task must extend read's deadline."""
        idle_calls = 0

        def idle_task() -> None:
            nonlocal idle_calls
            idle_calls += 1
            if idle_calls == 1:
                self.mav_ftp.accepted_reply_generation += 1
            elif idle_calls == 3:
                self.mav_ftp.done = True

        with (
            patch.object(self.mav_ftp, "_MAVFTP__send"),
            patch.object(self.mav_ftp.master, "recv_match", return_value=None) as recv_match,
            patch.object(self.mav_ftp, "idle_task", side_effect=idle_task) as idle,
            patch("ardupilot_methodic_configurator.backend_mavftp.logging.info"),
            patch(
                "ardupilot_methodic_configurator.backend_mavftp.time.time",
                side_effect=[0.0, 0.0, 1.0, 2.0, 6.0, 6.5],
            ),
        ):
            self.mav_ftp.read("remote.bin", 1)

        assert idle.call_count == 3
        assert recv_match.call_count == 3

    def test_duplicate_burst_reply_does_not_count_as_progress(self) -> None:
        """A duplicate burst packet must not renew read progress or stall time."""
        self.mav_ftp.master.source_system = 1
        self.mav_ftp.master.source_component = 1
        self.mav_ftp.fh = BytesIO()
        self.mav_ftp.filename = "remote.bin"
        self.mav_ftp.read_to_memory = True
        self.mav_ftp.requested_offset = 0
        self.mav_ftp.requested_size = 2
        self.mav_ftp.burst_size = 239
        self.mav_ftp.session = 1
        self.mav_ftp.pending_burst_seq = 1
        self.mav_ftp.pending_burst_offset = 0
        reply = FTP_OP(
            seq=1,
            session=1,
            opcode=OP_Ack,
            size=1,
            req_opcode=OP_BurstReadFile,
            burst_complete=0,
            offset=0,
            payload=b"x",
        )
        packet = Mock()
        packet.get_type.return_value = "FILE_TRANSFER_PROTOCOL"
        packet.get_srcSystem.return_value = 1
        packet.get_srcComponent.return_value = 1
        packet.target_system = 1
        packet.target_component = 1
        packet.payload = reply.pack()

        first_result = self.mav_ftp.mavlink_packet(packet)
        generation_after_first = self.mav_ftp.accepted_reply_generation
        last_burst_after_first = self.mav_ftp.last_burst_read
        second_result = self.mav_ftp.mavlink_packet(packet)

        assert first_result is not None
        assert first_result.error_code == FtpError.Success
        assert second_result is not None
        assert second_result.error_code == FtpError.Fail
        assert generation_after_first == 1
        assert self.mav_ftp.accepted_reply_generation == generation_after_first
        assert self.mav_ftp.last_burst_read == last_burst_after_first
        assert self.mav_ftp.duplicates == 1

    def test_zero_byte_advancing_burst_does_not_count_gap_creation_as_progress(self) -> None:
        """An empty out-of-order burst reply must not renew the read deadline."""
        self.mav_ftp.master.source_system = 1
        self.mav_ftp.master.source_component = 1
        self.mav_ftp.fh = BytesIO()
        self.mav_ftp.filename = "remote.bin"
        self.mav_ftp.read_to_memory = True
        self.mav_ftp.requested_offset = 0
        self.mav_ftp.requested_size = 2
        self.mav_ftp.burst_size = 239
        self.mav_ftp.session = 1
        self.mav_ftp.pending_burst_seq = 1
        self.mav_ftp.pending_burst_offset = 0
        self.mav_ftp.last_burst_read = 10.0
        reply = FTP_OP(
            seq=1,
            session=1,
            opcode=OP_Ack,
            size=0,
            req_opcode=OP_BurstReadFile,
            burst_complete=0,
            offset=1,
            payload=b"",
        )
        packet = Mock()
        packet.get_type.return_value = "FILE_TRANSFER_PROTOCOL"
        packet.get_srcSystem.return_value = 1
        packet.get_srcComponent.return_value = 1
        packet.target_system = 1
        packet.target_component = 1
        packet.payload = reply.pack()

        result = self.mav_ftp.mavlink_packet(packet)

        assert result is not None
        assert result.error_code == FtpError.Success
        assert self.mav_ftp.read_total == 0
        assert self.mav_ftp.reached_eof is False
        assert len(self.mav_ftp.read_gaps) == 1
        assert self.mav_ftp.accepted_reply_generation == 0
        assert self.mav_ftp.last_burst_read == 10.0

    def test_termination_cleanup_does_not_count_as_read_progress(self) -> None:
        """Resetting EOF during cleanup must not advance burst progress."""
        self.mav_ftp.master.source_system = 1
        self.mav_ftp.master.source_component = 1
        self.mav_ftp.fh = BytesIO()
        self.mav_ftp.filename = "remote.bin"
        self.mav_ftp.session = 1
        self.mav_ftp.pending_burst_seq = 1
        self.mav_ftp.pending_burst_offset = 0
        self.mav_ftp.reached_eof = True
        reply = FTP_OP(
            seq=1,
            session=1,
            opcode=OP_Ack,
            size=0,
            req_opcode=OP_BurstReadFile,
            burst_complete=0,
            offset=0,
            payload=b"",
        )
        packet = Mock()
        packet.get_type.return_value = "FILE_TRANSFER_PROTOCOL"
        packet.get_srcSystem.return_value = 1
        packet.get_srcComponent.return_value = 1
        packet.target_system = 1
        packet.target_component = 1
        packet.payload = reply.pack()

        def cleanup(_op: FTP_OP, _message: Mock) -> MAVFTPReturn:
            self.mav_ftp.reached_eof = False
            return MAVFTPReturn("BurstReadFile", FtpError.Success)

        with patch.object(self.mav_ftp, "_MAVFTP__handle_burst_read", side_effect=cleanup):
            result = self.mav_ftp.mavlink_packet(packet)

        assert result is not None
        assert result.error_code == FtpError.Success
        assert self.mav_ftp.accepted_reply_generation == 0

    def test_callback_can_close_download_buffer(self) -> None:
        """A download callback may close its buffer before completion cleanup."""
        self.mav_ftp.fh = BytesIO(b"data")
        self.mav_ftp.filename = "param.pck?withdefaults=1"
        self.mav_ftp.op_start = 1.0
        self.mav_ftp.read_gaps = []
        self.mav_ftp.reached_eof = True
        self.mav_ftp.read_total = 4
        self.mav_ftp.requested_offset = 0
        self.mav_ftp.requested_size = 4

        def consume_and_close(file_handle: BytesIO) -> MAVFTPReturn:
            file_handle.close()
            return MAVFTPReturn("GetParams", FtpError.Success)

        self.mav_ftp.callback = consume_and_close

        with patch.object(self.mav_ftp, "_MAVFTP__terminate_session") as terminate:
            assert self.mav_ftp._MAVFTP__check_read_finished()  # pylint: disable=protected-access

        terminate.assert_called_once()
        assert self.mav_ftp.read_complete
        assert self.mav_ftp.callback_failure is None

    def test_delayed_foreign_terminate_reply_does_not_count_as_accepted(self) -> None:
        """A delayed terminate reply for another client must not suppress idle expiry."""
        foreign_packet = Mock()
        foreign_packet.get_type.return_value = "FILE_TRANSFER_PROTOCOL"
        foreign_packet.target_system = 2
        foreign_packet.target_component = 1
        foreign_packet.payload = FTP_OP(
            seq=1,
            session=1,
            opcode=OP_Ack,
            size=0,
            req_opcode=OP_TerminateSession,
            burst_complete=0,
            offset=0,
            payload=None,
        ).pack()
        self.mav_ftp.master.source_system = 1
        self.mav_ftp.master.source_component = 1
        self.mav_ftp.pending_terminate_seq = 1
        self.mav_ftp.rx_delay_queue = [(0.0, 1, foreign_packet)]

        with (
            patch.object(self.mav_ftp.master, "recv_match", return_value=None),
            patch.object(self.mav_ftp, "_MAVFTP__idle_task", return_value=True) as idle,
        ):
            result = self.mav_ftp.process_ftp_reply("TerminateSession", timeout=1)

        idle.assert_called_once()
        assert result.error_code == FtpError.Fail

    def test_delayed_wrong_session_terminate_reply_does_not_count_as_accepted(self) -> None:
        """A valid packet for another FTP session must not satisfy termination."""
        packet = Mock()
        packet.get_type.return_value = "FILE_TRANSFER_PROTOCOL"
        packet.get_srcSystem.return_value = 1
        packet.get_srcComponent.return_value = 1
        packet.target_system = 1
        packet.target_component = 1
        packet.payload = FTP_OP(
            seq=1,
            session=(self.mav_ftp.session + 1) % 256,
            opcode=OP_Ack,
            size=0,
            req_opcode=OP_TerminateSession,
            burst_complete=0,
            offset=0,
            payload=None,
        ).pack()
        self.mav_ftp.master.source_system = 1
        self.mav_ftp.master.source_component = 1
        self.mav_ftp.pending_terminate_seq = 0
        self.mav_ftp.rx_delay_queue = [(0.0, 1, packet)]

        with (
            patch("ardupilot_methodic_configurator.backend_mavftp.time.monotonic", return_value=1.0),
            patch.object(self.mav_ftp.master, "recv_match", return_value=None),
            patch.object(self.mav_ftp, "_MAVFTP__idle_task", return_value=True) as idle,
        ):
            result = self.mav_ftp.process_ftp_reply("TerminateSession", timeout=1)

        idle.assert_called_once()
        assert result.error_code == FtpError.Fail

    def test_burst_stall_retry_is_capped(self) -> None:
        """A stalled burst must eventually terminate instead of retrying forever."""
        self.mav_ftp.fh = BytesIO()
        self.mav_ftp.filename = "remote.bin"
        self.mav_ftp.last_burst_read = 0.0
        self.mav_ftp.pending_burst_request = FTP_OP(
            seq=0,
            session=self.mav_ftp.session,
            opcode=OP_BurstReadFile,
            size=0,
            req_opcode=0,
            burst_complete=0,
            offset=0,
            payload=None,
        )
        terminate = Mock(side_effect=lambda **_kwargs: setattr(self.mav_ftp, "fh", None))

        with (
            patch.object(self.mav_ftp, "_MAVFTP__send") as send,
            patch.object(self.mav_ftp, "_MAVFTP__terminate_session", terminate),
            patch(
                "ardupilot_methodic_configurator.backend_mavftp.time.time",
                side_effect=[2.0 * index for index in range(40)],
            ),
        ):
            for _ in range(30):
                self.mav_ftp._MAVFTP__idle_task()  # pylint: disable=protected-access

        assert send.call_count == 10
        terminate.assert_called_once()
        assert self.mav_ftp.read_retries == 10

    def test_completed_file_download_publishes_staging_file_without_buffering_result(self) -> None:
        """A normal download atomically publishes its staging file without a second RAM copy."""
        self.mav_ftp.fh = Mock()
        self.mav_ftp.fh.tell.return_value = 4
        self.mav_ftp.fh.fileno.return_value = 42
        self.mav_ftp.fh_owned = True
        self.mav_ftp.temp_filename = "staging.bin"
        self.mav_ftp.filename = "destination.bin"
        self.mav_ftp.op_start = 1.0
        self.mav_ftp.read_gaps = []
        self.mav_ftp.reached_eof = True
        self.mav_ftp.read_total = 4
        self.mav_ftp.requested_offset = 0
        self.mav_ftp.requested_size = 4
        self.mav_ftp.remote_size_known = True

        with (
            patch(
                "ardupilot_methodic_configurator.backend_mavftp.os.fstat",
                return_value=Mock(st_size=4),
            ),
            patch("ardupilot_methodic_configurator.backend_mavftp.os.fsync"),
            patch("ardupilot_methodic_configurator.backend_mavftp.os.replace") as replace,
            patch.object(self.mav_ftp, "_MAVFTP__terminate_session") as terminate,
        ):
            assert self.mav_ftp._MAVFTP__check_read_finished()  # pylint: disable=protected-access

        self.mav_ftp.fh.read.assert_not_called()
        self.mav_ftp.fh.close.assert_called_once()
        replace.assert_called_once_with("staging.bin", "destination.bin")
        assert self.mav_ftp.temp_filename is None
        assert self.mav_ftp.get_result is None
        terminate.assert_called_once()
        assert "Wrote 4/4 bytes to destination.bin" in self.log_stream.getvalue()

    def test_directory_fsync_is_skipped_on_windows(self) -> None:
        """Windows cannot fsync a directory after publishing a staged file."""
        with (
            patch("ardupilot_methodic_configurator.backend_mavftp.os.name", "nt"),
            patch("ardupilot_methodic_configurator.backend_mavftp.os.open") as open_file,
            patch("ardupilot_methodic_configurator.backend_mavftp.os.fsync") as fsync,
        ):
            self.mav_ftp._MAVFTP__fsync_directory("C:\\downloads")  # pylint: disable=protected-access

        open_file.assert_not_called()
        fsync.assert_not_called()

    def test_console_idle_detection_default_matches_the_established_cli_value(self) -> None:
        """The standalone MAVFTP console uses the current MAVFTP idle timeout."""
        args = create_argument_parser().parse_args(["get", "remote.bin"])

        assert args.idle_detection_time == 3.7

    def test_directory_listing_default_timeout_refreshes_after_page_progress(self) -> None:
        """A default listing uses the retry budget and refreshes its timeout on each page."""
        self.mav_ftp.ftp_settings.list_time = 0
        result = MAVFTPReturn("ListDirectory", FtpError.Success)

        with (
            patch.object(self.mav_ftp, "_MAVFTP__send"),
            patch.object(self.mav_ftp, "_MAVFTP__initial_request_retry_budget", return_value=1.0),
            patch.object(self.mav_ftp, "_MAVFTP__process_command_reply", return_value=result) as process,
        ):
            assert self.mav_ftp.cmd_list(["/"]) is result

        process.assert_called_once_with(
            "ListDirectory",
            timeout=5.0,
            extend_timeout_on_no_sessions=True,
            refresh_list_timeout=True,
        )

    def test_event_directory_listing_default_timeout_uses_retry_budget(self) -> None:
        """Event-driven default listings use the initial request retry budget."""
        self.mav_ftp._managed_transport = True  # pylint: disable=protected-access
        self.mav_ftp.ftp_settings.list_time = 0

        with (
            patch.object(self.mav_ftp, "_MAVFTP__send"),
            patch.object(self.mav_ftp, "_MAVFTP__initial_request_retry_budget", return_value=1.0),
        ):
            result = self.mav_ftp.cmd_list(["/"], wait=False)

        assert result.error_code == FtpError.Success
        assert self.mav_ftp._event_timeout == 5.0  # pylint: disable=protected-access

    def test_directory_listing_explicit_timeout_remains_a_total_budget(self) -> None:
        """An explicit listing timeout is passed as a total budget without refresh."""
        result = MAVFTPReturn("ListDirectory", FtpError.Success)
        self.mav_ftp.ftp_settings.list_time = 0

        with (
            patch.object(self.mav_ftp, "_MAVFTP__send"),
            patch.object(self.mav_ftp, "_MAVFTP__process_command_reply", return_value=result) as process,
        ):
            assert self.mav_ftp.cmd_list(["/"], timeout=12.0) is result

        process.assert_called_once_with(
            "ListDirectory",
            timeout=12.0,
            extend_timeout_on_no_sessions=False,
            refresh_list_timeout=False,
        )

    def test_event_directory_listing_explicit_timeout_remains_a_total_budget(self) -> None:
        """An event-driven listing keeps its explicitly supplied total budget."""
        self.mav_ftp._managed_transport = True  # pylint: disable=protected-access
        self.mav_ftp.ftp_settings.list_time = 0

        with patch.object(self.mav_ftp, "_MAVFTP__send"):
            result = self.mav_ftp.cmd_list(["/"], timeout=12.0, wait=False)

        assert result.error_code == FtpError.Success
        assert self.mav_ftp._event_timeout == 12.0  # pylint: disable=protected-access
        assert self.mav_ftp._event_extend_timeout_on_no_sessions is False  # pylint: disable=protected-access

    def test_listing_timeout_refreshes_only_when_default_page_progress_is_enabled(self) -> None:
        """Accepted listing progress refreshes a default deadline, while explicit budgets expire."""

        def check_timeout(refresh: bool, expected_receives: int) -> None:
            clock = [0.0]
            receive_times = iter((4.0, 8.5, 9.1))

            def receive_match(**_kwargs) -> None:
                clock[0] = next(receive_times)
                if clock[0] == 4.0:
                    self.mav_ftp.accepted_reply_generation += 1
                    self.mav_ftp.dir_offset += 1

            self.mav_ftp.accepted_reply_generation = 0
            self.mav_ftp.dir_offset = 0
            self.mav_ftp._next_list_timeout_refresh = refresh  # pylint: disable=protected-access
            with (
                patch(
                    "ardupilot_methodic_configurator.backend_mavftp.time",
                    SimpleNamespace(time=lambda: clock[0]),
                ),
                patch.object(self.mav_ftp.master, "recv_match", side_effect=receive_match) as receive,
                patch.object(self.mav_ftp, "idle_task", return_value=False),
                patch.object(self.mav_ftp, "_MAVFTP__has_active_session", return_value=False),
            ):
                result = self.mav_ftp.process_ftp_reply("ListDirectory", timeout=5.0)

            assert result.error_code == FtpError.RemoteReplyTimeout
            assert receive.call_count == expected_receives

        for refresh, expected_receives in ((True, 3), (False, 2)):
            with self.subTest(refresh=refresh):
                check_timeout(refresh, expected_receives)

    def test_file_download_does_not_expose_a_stale_synchronous_read_result(self) -> None:
        """Streaming downloads clear a result left by a preceding synchronous read."""
        self.mav_ftp.get_result = b"old read result"

        with patch.object(self.mav_ftp, "_MAVFTP__send"):
            result = self.mav_ftp.cmd_get(["remote.bin"])

        assert result.error_code == FtpError.Success
        assert self.mav_ftp.get_result is None

    def test_sysfs_download_treats_placeholder_size_as_an_upper_bound(self) -> None:
        """Generated @SYS files finish at EOF instead of their placeholder stat size."""
        with tempfile.TemporaryDirectory() as directory:
            destination = Path(directory) / "uarts.txt"
            self._finish_short_download("/@SYS/uarts.txt", destination, 100000)
            assert destination.read_bytes() == b"data"
            assert self.mav_ftp.callback_failure is None

    def test_param_download_treats_estimated_size_as_an_upper_bound(self) -> None:
        """Packed parameter files finish at EOF instead of their estimated size."""
        with tempfile.TemporaryDirectory() as directory:
            destination = Path(directory) / "param.pck"
            self._finish_short_download("/@PARAM/param.pck", destination, 100000)
            assert destination.read_bytes() == b"data"
            assert self.mav_ftp.callback_failure is None

    def test_sysfs_exact_size_files_reject_short_downloads(self) -> None:
        """Storage and crash dumps retain their authoritative OpenFileRO sizes."""
        for remote in ("/@SYS/storage.bin", "/@SYS/crash_dump.bin"):
            with self.subTest(remote=remote), tempfile.TemporaryDirectory() as directory:
                destination = Path(directory) / "original.bin"
                destination.write_bytes(b"original")
                self._finish_short_download(remote, destination, 16384)
                assert destination.read_bytes() == b"original"
                assert self.mav_ftp.callback_failure.error_code == FtpError.InvalidDataSize

    def test_param_download_preserves_existing_destination_when_staging_loses_received_bytes(self) -> None:
        """
        Reject a truncated staging file even when the remote size is only an estimate.

        GIVEN: An existing destination and four received bytes from a packed parameter file
        WHEN: The staging file is truncated to three bytes before EOF publication
        THEN: The original destination is preserved and the incomplete staging file is removed
        """
        # Arrange (Given): Preserve a previously downloaded parameter file.
        with tempfile.TemporaryDirectory() as directory:
            destination = Path(directory) / "param.pck"
            destination.write_bytes(b"original")

            # Act (When): Lose one received byte before publishing at EOF.
            self._finish_short_download("/@PARAM/param.pck", destination, 100000, truncate_to=3)

            # Assert (Then): Report data loss without replacing the existing file.
            assert destination.read_bytes() == b"original"
            assert self.mav_ftp.callback_failure.error_code == FtpError.InvalidDataSize
            assert set(Path(directory).iterdir()) == {destination}

    def _finish_short_download(
        self, remote: str, destination: Path, advertised_size: int, *, truncate_to: int | None = None
    ) -> None:
        """Drive the real open reply and EOF publication path with a short payload."""
        with patch.object(self.mav_ftp, "_MAVFTP__send"):
            result = self.mav_ftp.cmd_get([remote, str(destination)])
            assert result.error_code == FtpError.Success
            reply = FTP_OP(
                seq=self.mav_ftp.seq,
                session=self.mav_ftp.session,
                opcode=OP_Ack,
                size=4,
                req_opcode=0,
                burst_complete=0,
                offset=0,
                payload=bytearray(struct.pack("<I", advertised_size)),
            )
            self.mav_ftp._MAVFTP__handle_open_ro_reply(reply, None)  # pylint: disable=protected-access
            self.mav_ftp.fh.write(b"data")
            if truncate_to is not None:
                self.mav_ftp.fh.truncate(truncate_to)
            self.mav_ftp.read_total = 4
            self.mav_ftp.reached_eof = True
            with patch.object(
                self.mav_ftp, "process_ftp_reply", return_value=MAVFTPReturn("TerminateSession", FtpError.Success)
            ):
                assert self.mav_ftp._MAVFTP__check_read_finished()  # pylint: disable=protected-access

    def test_cancel_releases_staging_when_termination_send_fails(self) -> None:
        """A lost link cannot leave an open staging handle behind after cancel."""
        with tempfile.TemporaryDirectory() as directory:
            staging = Path(directory) / "staging.bin"
            self.mav_ftp.fh = staging.open("wb+")
            self.mav_ftp.fh_owned = True
            self.mav_ftp.temp_filename = str(staging)
            with patch.object(self.mav_ftp, "_MAVFTP__send", side_effect=OSError("disconnected")):
                result = self.mav_ftp.cmd_cancel()
            assert result.error_code == FtpError.RemoteReplyTimeout
            assert self.mav_ftp.fh is None
            assert not staging.exists()

    def test_cancel_releases_staging_when_delayed_termination_send_fails(self) -> None:
        """A queued termination send failure must still finish local cleanup."""
        with tempfile.TemporaryDirectory() as directory:
            staging = Path(directory) / "staging.bin"
            self.mav_ftp.fh = staging.open("wb+")
            self.mav_ftp.fh_owned = True
            self.mav_ftp.temp_filename = str(staging)
            old_session = self.mav_ftp.session
            self.mav_ftp.ftp_settings.pkt_lag_tx = 1.0
            with (
                patch("ardupilot_methodic_configurator.backend_mavftp.time.monotonic", side_effect=[0.0, 1.0]),
                patch.object(self.mock_master, "recv_match", return_value=None),
                patch.object(self.mav_ftp, "_MAVFTP__transmit_payload", side_effect=OSError("link lost")),
            ):
                result = self.mav_ftp.cmd_cancel()

            assert result.error_code == FtpError.RemoteReplyTimeout
            assert self.mav_ftp.fh is None
            assert not staging.exists()
            assert self.mav_ftp.pending_terminate_seq is None
            assert not self.mav_ftp.tx_delay_queue
            assert self.mav_ftp.session == (old_session + 1) % 256

    def test_termination_retry_send_failure_still_advances_session(self) -> None:
        """A failed retry cannot turn a completed download into an exception."""
        old_session = self.mav_ftp.session
        timeout = MAVFTPReturn("TerminateSession", FtpError.RemoteReplyTimeout)
        with (
            patch.object(self.mav_ftp, "_MAVFTP__send", side_effect=[None, OSError("link lost")]),
            patch.object(self.mav_ftp, "process_ftp_reply", return_value=timeout),
        ):
            result = self.mav_ftp.cmd_cancel()
        assert result.error_code == FtpError.RemoteReplyTimeout
        assert self.mav_ftp.pending_terminate_seq is None
        assert self.mav_ftp.session == (old_session + 1) % 256

    def test_published_download_survives_termination_retry_send_failure(self) -> None:
        """A lost termination retry cannot report a published file as failed."""
        with tempfile.TemporaryDirectory() as directory:
            destination = Path(directory) / "download.bin"
            old_session = self.mav_ftp.session
            with patch.object(self.mav_ftp, "_MAVFTP__send"):
                assert self.mav_ftp.cmd_get(["remote.bin", str(destination)]).error_code == FtpError.Success
                reply = FTP_OP(self.mav_ftp.seq, self.mav_ftp.session, OP_Ack, 4, 0, 0, 0, bytearray(struct.pack("<I", 4)))
                self.mav_ftp._MAVFTP__handle_open_ro_reply(reply, None)  # pylint: disable=protected-access
            self.mav_ftp.fh.write(b"data")
            self.mav_ftp.read_total = 4
            self.mav_ftp.reached_eof = True
            timeout = MAVFTPReturn("TerminateSession", FtpError.RemoteReplyTimeout)
            with (
                patch.object(self.mav_ftp, "_MAVFTP__send", side_effect=[None, OSError("link lost")]),
                patch.object(self.mav_ftp, "process_ftp_reply", return_value=timeout),
            ):
                assert self.mav_ftp._MAVFTP__check_read_finished()  # pylint: disable=protected-access
            assert destination.read_bytes() == b"data"
            assert self.mav_ftp.read_complete
            assert self.mav_ftp.session == (old_session + 1) % 256

    def test_failed_cancel_does_not_retry_old_open(self) -> None:
        """Cancel suppresses retransmission even when termination cannot be sent."""
        self.mav_ftp.last_op = FTP_OP(1, 0, OP_OpenFileRO, 0, 0, 0, 0, None)
        self.mav_ftp.op_start = 1.0
        send_error = OSError("link lost")

        def failed_send(_operation: FTP_OP) -> None:
            self.mav_ftp.request_cancelled = False
            raise send_error

        with patch.object(self.mav_ftp, "_MAVFTP__send", side_effect=failed_send):
            self.mav_ftp.cmd_cancel()
        assert self.mav_ftp.request_cancelled
        assert self.mav_ftp.op_start is None
        with patch.object(self.mav_ftp, "_MAVFTP__send") as send:
            self.mav_ftp._MAVFTP__idle_task()  # pylint: disable=protected-access
        send.assert_not_called()

    def test_failed_download_progress_callback_is_logged_once_and_data_continues(self) -> None:
        """A broken UI callback does not abort a good download or flood the log."""
        self.mav_ftp.fh = BytesIO()
        self.mav_ftp.remote_file_size = 8
        progress = Mock(side_effect=RuntimeError("UI closed"))
        self.mav_ftp.callback_progress = progress
        with patch.object(self.mav_ftp, "_MAVFTP__terminate_session") as terminate:
            for offset in (0, 4):
                packet = FTP_OP(1, 0, OP_Ack, 4, OP_ReadFile, 0, offset, b"data")
                assert self.mav_ftp._MAVFTP__write_payload(packet)  # pylint: disable=protected-access
        assert self.mav_ftp.fh.getvalue() == b"datadata"
        progress.assert_called_once()
        terminate.assert_not_called()
        assert self.log_stream.getvalue().count("download progress callback failed") == 1

    def test_websocket_batch_uses_link_write_for_websocket_framing(self) -> None:
        """Batched packets use write() for both pymavlink WebSocket link classes."""
        for link_name in ("mavwebsocket", "mavwebsocket_client"):
            with self.subTest(link_name=link_name):
                port = Mock()
                port.type = socket.SOCK_STREAM
                link = type(link_name, (), {})()
                link.port = port
                link.write = Mock(return_value=None)
                mav = SimpleNamespace(file=link, file_transfer_protocol_encode=Mock())
                self.mav_ftp.master = SimpleNamespace(mav=mav)
                packets = iter((b"first", b"second"))

                def collect_packet(_operation, *, writer, packet_iterator=packets) -> None:
                    writer.write(next(packet_iterator))

                with patch.object(
                    self.mav_ftp,
                    "_MAVFTP__send",
                    side_effect=collect_packet,
                ):
                    self.mav_ftp._MAVFTP__send_batch([Mock(), Mock()])  # pylint: disable=protected-access

                link.write.assert_called_once_with(b"firstsecond")  # pylint: disable=no-member
                port.sendall.assert_not_called()

    def test_write_payload_releases_staging_after_disk_write_failure(self) -> None:
        """A staging-file write failure terminates the transfer and reports a recoverable error."""
        self.mav_ftp.fh = Mock()
        self.mav_ftp.fh.tell.return_value = 0
        self.mav_ftp.fh.write.side_effect = OSError("disk full")
        op = FTP_OP(
            seq=1,
            session=1,
            opcode=OP_Ack,
            size=4,
            req_opcode=OP_ReadFile,
            burst_complete=0,
            offset=0,
            payload=b"data",
        )

        with patch.object(self.mav_ftp, "_MAVFTP__terminate_session") as terminate:
            assert not self.mav_ftp._MAVFTP__write_payload(op)  # pylint: disable=protected-access

        assert self.mav_ftp.callback_failure is not None
        assert self.mav_ftp.callback_failure.error_code == FtpError.Fail
        terminate.assert_called_once()

    def test_process_ftp_reply_propagates_getparams_callback_failure(self) -> None:
        """A parameter-decoding callback failure makes the transfer fail, enabling fallback."""
        callback_failure = MAVFTPReturn("GetParams", FtpError.Fail)
        packet_result = MAVFTPReturn("BurstReadFile", FtpError.Success)
        # pylint: disable=duplicate-code
        self.mav_ftp.master = Mock()
        reply = FTP_OP(
            seq=1,
            session=0,
            opcode=OP_Ack,
            size=0,
            req_opcode=OP_ResetSessions,
            burst_complete=0,
            offset=0,
            payload=None,
        )
        # pylint: enable=duplicate-code
        packet = Mock()
        packet.get_type.return_value = "FILE_TRANSFER_PROTOCOL"
        packet.get_srcSystem.return_value = 1
        packet.get_srcComponent.return_value = 1
        packet.target_system = 1
        packet.target_component = 1
        packet.payload = reply.pack()
        self.mav_ftp.master.source_system = 1
        self.mav_ftp.master.source_component = 1
        self.mav_ftp.master.recv_match.return_value = packet

        def simulate_finished_transfer(_message: object) -> MAVFTPReturn:
            self.mav_ftp.callback_failure = callback_failure
            return packet_result

        with patch.object(self.mav_ftp, "_MAVFTP__mavlink_packet", side_effect=simulate_finished_transfer):
            result = self.mav_ftp.process_ftp_reply("getparams", timeout=5)

        assert result is callback_failure

    def test_param_decode_rejects_truncated_parameter_record(self) -> None:
        """A packed parameter record missing its value must return no data."""
        payload = PARAM_HEADER_STRUCT.pack(PARAM_MAGIC, 1, 1) + b"\x01\x00A"

        assert MAVFTP.ftp_param_decode(payload) is None

    def test_param_decode_decodes_plain_parameter_value(self) -> None:
        """A packed parameter record is decoded into its name, value, and type."""
        payload = PARAM_HEADER_STRUCT.pack(PARAM_MAGIC, 1, 1)
        payload += b"\x04\x30TEST" + struct.pack("<f", 12.5)

        result = MAVFTP.ftp_param_decode(payload)

        assert result is not None
        assert result.params == [(b"TEST", 12.5, 4)]
        assert result.defaults is None

    def test_param_decode_accepts_subset_response(self) -> None:
        """A subset response has fewer transmitted parameters than the total count."""
        payload = PARAM_HEADER_STRUCT.pack(PARAM_MAGIC, 1, 2)
        payload += b"\x04\x30TEST" + struct.pack("<f", 12.5)

        result = MAVFTP.ftp_param_decode(payload)

        assert result is not None
        assert result.params == [(b"TEST", 12.5, 4)]

    def test_param_decode_decodes_explicit_default_value(self) -> None:
        """A defaults record keeps the transmitted default value."""
        payload = PARAM_HEADER_STRUCT.pack(PARAM_MAGIC_WITH_DEFAULTS, 1, 1)
        payload += b"\x14\x30RATE" + struct.pack("<ff", 12.5, 10.0)

        result = MAVFTP.ftp_param_decode(payload)

        assert result is not None
        assert result.params == [(b"RATE", 12.5, 4)]
        assert result.defaults == [(b"RATE", 10.0, 4)]

    def test_param_decode_handles_shared_names_and_padding(self) -> None:
        """Padding and a shared name prefix are ignored and reconstructed correctly."""
        payload = PARAM_HEADER_STRUCT.pack(PARAM_MAGIC, 2, 2)
        payload += b"\x01\x20FOO" + struct.pack("<b", 1)
        payload += b"\x00\x00\x01\x02B" + struct.pack("<b", 2)

        result = MAVFTP.ftp_param_decode(payload)

        assert result is not None
        assert result.params == [(b"FOO", 1, 1), (b"FOB", 2, 1)]

    def test_param_decode_rejects_invalid_shared_name_prefix(self) -> None:
        """A record cannot reference more prefix bytes than its predecessor contains."""
        payload = PARAM_HEADER_STRUCT.pack(PARAM_MAGIC, 1, 1) + b"\x01\x0fA\x05"

        assert MAVFTP.ftp_param_decode(payload) is None

    def test_param_decode_rejects_truncated_parameter_header(self) -> None:
        """
        A packed parameter file with an incomplete record header is rejected.

        GIVEN: A valid packed-parameter file header followed by one record-header byte
        WHEN: MAVFTP decodes the parameter data
        THEN: It returns no data instead of attempting to unpack an incomplete header
        """
        # Arrange (Given): A header followed by only the parameter type byte
        payload = PARAM_HEADER_STRUCT.pack(PARAM_MAGIC, 1, 1) + b"\x01"

        # Act (When): Decode the incomplete packed parameter data
        result = MAVFTP.ftp_param_decode(payload)

        # Assert (Then): The invalid file is rejected safely
        assert result is None

    def test_getparams_read_error_returns_ftp_error_instead_of_exiting(self) -> None:
        """
        A packed parameter file read error is returned to the caller.

        GIVEN: MAVFTP supplies a parameter file handler whose read fails
        WHEN: The parameter download callback processes the file
        THEN: It returns an FTP failure rather than terminating the application
        """
        # Arrange (Given): A file handler that cannot be read
        unreadable_file = Mock()
        unreadable_file.read.side_effect = OSError("read failed")
        self.mav_ftp.cmd_get = Mock()
        self.mav_ftp.cmd_get.side_effect = lambda _args, callback, **_kwargs: callback(unreadable_file)

        # Act (When): Request the packed parameters
        result = self.mav_ftp.cmd_getparams(["values.param", "defaults.param"])

        # Assert (Then): The caller receives a recoverable FTP failure
        assert result.error_code == FtpError.Fail

    @staticmethod
    def ftp_operation(seq: int, opcode: int, req_opcode: int, payload: bytearray) -> FTP_OP:
        return FTP_OP(
            seq=seq, session=1, opcode=opcode, size=0, req_opcode=req_opcode, burst_complete=0, offset=0, payload=payload
        )

    def test_decode_ftp_ack_and_nack(self) -> None:
        # Test cases grouped by expected outcome
        test_cases = [
            {
                "name": "Successful Operation",
                "op": self.ftp_operation(seq=1, opcode=OP_Ack, req_opcode=OP_ListDirectory, payload=None),
                "expected_message": "ListDirectory succeeded",
            },
            {
                "name": "Generic Failure",
                "op": self.ftp_operation(seq=2, opcode=OP_Nack, req_opcode=OP_ListDirectory, payload=bytes([FtpError.Fail])),
                "expected_message": "ListDirectory failed, generic error",
            },
            {
                "name": "System Error",
                "op": self.ftp_operation(
                    seq=3, opcode=OP_Nack, req_opcode=OP_ListDirectory, payload=bytes([FtpError.FailErrno, 1])
                ),  # System error 1
                "expected_message": "ListDirectory failed, system error 1",
            },
            {
                "name": "Invalid Data Size",
                "op": self.ftp_operation(
                    seq=4, opcode=OP_Nack, req_opcode=OP_ListDirectory, payload=bytes([FtpError.InvalidDataSize])
                ),
                "expected_message": "ListDirectory failed, invalid data size",
            },
            {
                "name": "Invalid Session",
                "op": self.ftp_operation(
                    seq=5, opcode=OP_Nack, req_opcode=OP_ListDirectory, payload=bytes([FtpError.InvalidSession])
                ),
                "expected_message": "ListDirectory failed, session is not currently open",
            },
            {
                "name": "No Sessions Available",
                "op": self.ftp_operation(
                    seq=6, opcode=OP_Nack, req_opcode=OP_ListDirectory, payload=bytes([FtpError.NoSessionsAvailable])
                ),
                "expected_message": "ListDirectory failed, no sessions available",
            },
            {
                "name": "End of File",
                "op": self.ftp_operation(
                    seq=7, opcode=OP_Nack, req_opcode=OP_ListDirectory, payload=bytes([FtpError.EndOfFile])
                ),
                "expected_message": "ListDirectory failed, offset past end of file",
            },
            {
                "name": "Unknown Command",
                "op": self.ftp_operation(
                    seq=8, opcode=OP_Nack, req_opcode=OP_ListDirectory, payload=bytes([FtpError.UnknownCommand])
                ),
                "expected_message": "ListDirectory failed, unknown command",
            },
            {
                "name": "File Exists",
                "op": self.ftp_operation(
                    seq=9, opcode=OP_Nack, req_opcode=OP_ListDirectory, payload=bytes([FtpError.FileExists])
                ),
                "expected_message": "ListDirectory failed, file/directory already exists",
            },
            {
                "name": "File Protected",
                "op": self.ftp_operation(
                    seq=10, opcode=OP_Nack, req_opcode=OP_ListDirectory, payload=bytes([FtpError.FileProtected])
                ),
                "expected_message": "ListDirectory failed, file/directory is protected",
            },
            {
                "name": "File Not Found",
                "op": self.ftp_operation(
                    seq=11, opcode=OP_Nack, req_opcode=OP_ListDirectory, payload=bytes([FtpError.FileNotFound])
                ),
                "expected_message": "ListDirectory failed, file/directory not found",
            },
            {
                "name": "No Error Code in Payload",
                "op": self.ftp_operation(seq=12, opcode=OP_Nack, req_opcode=OP_ListDirectory, payload=None),
                "expected_message": "ListDirectory failed, payload contains no error code",
            },
            {
                "name": "No Error Code in Nack",
                "op": self.ftp_operation(
                    seq=13, opcode=OP_Nack, req_opcode=OP_ListDirectory, payload=bytes([FtpError.Success])
                ),
                "expected_message": "ListDirectory failed, no error code",
            },
            {
                "name": "No Filesystem Error in Payload",
                "op": self.ftp_operation(
                    seq=14, opcode=OP_Nack, req_opcode=OP_ListDirectory, payload=bytes([FtpError.FailErrno])
                ),
                "expected_message": "ListDirectory failed, file-system error missing in payload",
            },
            {
                "name": "Invalid Error Code",
                "op": self.ftp_operation(
                    seq=15, opcode=OP_Nack, req_opcode=OP_ListDirectory, payload=bytes([FtpError.InvalidErrorCode])
                ),
                "expected_message": "ListDirectory failed, invalid error code",
            },
            {
                "name": "Payload Too Large",
                "op": self.ftp_operation(seq=16, opcode=OP_Nack, req_opcode=OP_ListDirectory, payload=bytes([0, 0, 0])),
                "expected_message": "ListDirectory failed, payload is too long",
            },
            {
                "name": "Invalid Opcode",
                "op": self.ftp_operation(seq=17, opcode=126, req_opcode=OP_ListDirectory, payload=None),
                "expected_message": "ListDirectory failed, invalid opcode 126",
            },
            {
                "name": "Unknown Opcode in Request",
                "op": self.ftp_operation(
                    seq=19, opcode=OP_Nack, req_opcode=OP_ListDirectory, payload=bytes([FtpError.UnknownCommand])
                ),  # Assuming 100 is an unknown opcode
                "expected_message": "ListDirectory failed, unknown command",
            },
            {
                "name": "Payload with System Error",
                "op": self.ftp_operation(
                    seq=20, opcode=OP_Nack, req_opcode=OP_ListDirectory, payload=bytes([FtpError.FailErrno, 2])
                ),  # System error 2
                "expected_message": "ListDirectory failed, system error 2",
            },
            {
                "name": "Invalid Error Code in Payload",
                "op": self.ftp_operation(
                    seq=21, opcode=OP_Nack, req_opcode=OP_ListDirectory, payload=bytes([105])
                ),  # Assuming 105 is an invalid error code
                "expected_message": "ListDirectory failed, invalid error code 105",
            },
            {
                "name": "Invalid Opcode with Payload",
                "op": self.ftp_operation(
                    seq=23, opcode=126, req_opcode=OP_ReadFile, payload=bytes([1, 1])
                ),  # Invalid opcode with payload
                "expected_message": "ReadFile failed, invalid opcode 126",
            },
            # Add more test cases as needed...
        ]

        for case in test_cases:
            ret = self.mav_ftp._MAVFTP__decode_ftp_ack_and_nack(case["op"])  # pylint: disable=protected-access
            ret.display_message()
            log_output = self.log_stream.getvalue().strip()
            expected_message = str(case["expected_message"])
            assert expected_message in log_output, (
                f"Test {case['name']}: Expected {case['expected_message']} but got {log_output}"
            )
            self.log_stream.seek(0)
            self.log_stream.truncate(0)

        # Invalid Arguments
        ret = MAVFTPReturn("Command arguments", FtpError.InvalidArguments)
        ret.display_message()
        log_output = self.log_stream.getvalue().strip()
        assert "Command arguments failed, invalid arguments" in log_output, "Expected invalid arguments message"
        self.log_stream.seek(0)
        self.log_stream.truncate(0)

        # Test for unknown error code in display_message
        op = self.ftp_operation(seq=22, opcode=OP_Nack, req_opcode=OP_ListDirectory, payload=bytes([255]))
        ret = self.mav_ftp._MAVFTP__decode_ftp_ack_and_nack(op, "ListDirectory")  # pylint: disable=protected-access
        ret.error_code = 125  # Set error code to 125 to trigger unknown error message
        ret.display_message()
        log_output = self.log_stream.getvalue().strip()
        assert "ListDirectory failed, unknown error 125 in display_message()" in log_output, (
            "Expected unknown error message for unknown error code"
        )
        self.log_stream.seek(0)
        self.log_stream.truncate(0)

        # Put already in progress
        ret = MAVFTPReturn("Put", FtpError.PutAlreadyInProgress)
        ret.display_message()
        log_output = self.log_stream.getvalue().strip()
        assert "Put failed, put already in progress" in log_output, "Expected put already in progress message"
        self.log_stream.seek(0)
        self.log_stream.truncate(0)

        # Fail to open local file
        ret = MAVFTPReturn("Put", FtpError.FailToOpenLocalFile)
        ret.display_message()
        log_output = self.log_stream.getvalue().strip()
        assert "Put failed, failed to open local file" in log_output, "Expected fail to open local file message"
        self.log_stream.seek(0)
        self.log_stream.truncate(0)

        # Remote Reply Timeout
        ret = MAVFTPReturn("Put", FtpError.RemoteReplyTimeout)
        ret.display_message()
        log_output = self.log_stream.getvalue().strip()
        assert "Put failed, remote reply timeout" in log_output, "Expected remote reply timeout message"
        self.log_stream.seek(0)
        self.log_stream.truncate(0)


class TestMAVFTPWritePathCrashes(unittest.TestCase):
    """Test MAVFTP write path crash fixes."""

    def setUp(self) -> None:
        self.mock_master = mavutil.mavlink_connection(device="udp:localhost:0", source_system=1)
        self.mav_ftp = MAVFTP(self.mock_master, target_system=1, target_component=1)

    def test_send_more_writes_none_write_list_does_not_crash(self) -> None:
        """Bug fix: len(None) TypeError when write_list is None."""
        self.mav_ftp.write_list = None
        try:
            self.mav_ftp._MAVFTP__send_more_writes()  # pylint: disable=protected-access
        except TypeError as e:
            self.fail(f"__send_more_writes raised TypeError with None write_list: {e}")

    def test_handle_write_reply_empty_file_does_not_crash(self) -> None:
        """Bug fix: ZeroDivisionError when uploading empty file (write_total=0)."""
        self.mav_ftp.write_total = 0
        self.mav_ftp.write_block_size = 239
        self.mav_ftp.write_list = set()
        self.mav_ftp.write_recv_idx = -1
        self.mav_ftp.write_pending = 0
        self.mav_ftp.write_acks = 0
        self.mav_ftp.put_callback_progress = None
        op = FTP_OP(seq=1, session=1, opcode=OP_Ack, size=0, req_opcode=0, burst_complete=0, offset=0, payload=None)
        try:
            self.mav_ftp._MAVFTP__handle_write_reply(op, None)  # pylint: disable=protected-access
        except ZeroDivisionError as e:
            self.fail(f"__handle_write_reply raised ZeroDivisionError for empty file: {e}")

    def test_unknown_remote_size_still_reports_download_progress(self) -> None:
        """Downloads without a reported size still notify callbacks so they can be cancelled."""
        self.mav_ftp.fh = BytesIO()
        self.mav_ftp.remote_file_size = 0
        progress_callback = Mock()
        operation = FTP_OP(
            seq=1,
            session=1,
            opcode=OP_Ack,
            size=4,
            req_opcode=OP_ReadFile,
            burst_complete=0,
            offset=0,
            payload=b"data",
        )
        self.mav_ftp.callback_progress = progress_callback

        self.mav_ftp._MAVFTP__write_payload(operation)  # pylint: disable=protected-access

        progress_callback.assert_called_once_with(0.0)

    def test_send_more_writes_none_guard_at_line_886(self) -> None:
        """Bug fix: Missing None guard before len(write_list) at line 886."""
        self.mav_ftp.write_list = None
        self.mav_ftp.write_file_size = 0
        try:
            self.mav_ftp._MAVFTP__send_more_writes()  # pylint: disable=protected-access
        except TypeError as e:
            self.fail(f"__send_more_writes raised TypeError at len(write_list) guard: {e}")


@pytest.fixture(name="slow_serial_mavftp")
def _slow_serial_mavftp() -> MAVFTP:
    """Provide an FTP client with only the external 57600-baud transport mocked."""
    master = Mock(baud=57600, source_system=255, source_component=190)
    return MAVFTP(master, target_system=1, target_component=1, settings=create_mavftp_settings(master), reset_sessions=False)


def _ftp_reply_packet(client: MAVFTP, operation: FTP_OP) -> Mock:
    """Wrap a real encoded FTP operation in an incoming MAVLink envelope."""
    message = Mock(
        target_system=client.master.source_system,
        target_component=client.master.source_component,
        payload=operation.pack(),
    )
    message.get_type.return_value = "FILE_TRANSFER_PROTOCOL"
    message.get_srcSystem.return_value = client.target_system
    message.get_srcComponent.return_value = client.target_component
    return message


@pytest.mark.parametrize("baud", [57600, 115200, None])
def test_protocol_defaults_are_transport_neutral(baud: int | None) -> None:
    """
    The standalone protocol leaves application-specific link policy to its callers.

    GIVEN: A slow serial, fast serial, or network connection
    WHEN: The protocol client is constructed directly without injected settings
    THEN: The same transport-neutral timing defaults are used
    """
    client = MAVFTP(Mock(baud=baud), 1, 1, reset_sessions=False)

    assert (
        client.ftp_settings.idle_detection_time,
        client.ftp_settings.read_retry_time,
        client.ftp_settings.retry_time,
    ) == (3.7, 1.0, 0.5)


def test_slow_serial_link_preserves_explicit_ftp_settings() -> None:
    """
    Caller-provided settings remain authoritative even on telemetry.

    GIVEN: A slow serial connection and explicitly chosen FTP timing
    WHEN: An FTP client is constructed with those settings
    THEN: Automatic defaults do not overwrite the caller's configuration
    """
    settings = MAVFTPSettings(
        [
            ("idle_detection_time", float, 4.0),
            ("read_retry_time", float, 1.5),
            ("retry_time", float, 0.75),
            ("burst_read_size", int, 80),
            ("write_qsize", int, 5),
        ]
    )

    client = MAVFTP(Mock(baud=57600), 1, 1, settings=settings, reset_sessions=False)

    assert client.ftp_settings is settings
    assert client.ftp_settings.retry_time == 0.75


def test_user_can_download_parameters_over_a_delayed_telemetry_burst(slow_serial_mavftp: MAVFTP, tmp_path: Path) -> None:
    """
    A delayed open, long incoming burst, and delayed cleanup complete successfully.

    GIVEN: A 57600-baud link with a fast previous RTT and buffered telemetry replies
    WHEN: Packed parameters arrive over a burst longer than the idle threshold
    THEN: Values and defaults are saved without retransmitting the progressing burst
    """
    client = slow_serial_mavftp
    client.update_rtt(0.01)
    packed = PARAM_HEADER_STRUCT.pack(PARAM_MAGIC_WITH_DEFAULTS, 1, 1)
    packed += b"\x14\x30RATE" + struct.pack("<ff", 12.5, 10.0)
    values = tmp_path / "values.param"
    defaults = tmp_path / "defaults.param"
    clock = [0.0]
    state = SimpleNamespace(offset=0, next_data=6.0, terminate_started=None)
    params = FlightControllerParams(connection_manager=Mock(master=client.master))

    def receive(**_kwargs: object) -> Mock | None:
        clock[0] += 0.25
        request = client.last_op
        assert request is not None
        if request.opcode == OP_OpenFileRO:
            if clock[0] < 4.0:
                return None
            operation = FTP_OP(
                request.seq + 1, client.session, OP_Ack, 4, OP_OpenFileRO, 0, 0, bytearray(struct.pack("<I", len(packed)))
            )
        elif request.opcode == OP_BurstReadFile:
            if clock[0] < state.next_data:
                return None
            state.next_data += 2.0
            eof = state.offset == len(packed)
            payload = bytearray([FtpError.EndOfFile]) if eof else bytearray(packed[state.offset : state.offset + 1])
            assert client.pending_burst_seq is not None
            operation = FTP_OP(
                client.pending_burst_seq + state.offset,
                client.session,
                OP_Nack if eof else OP_Ack,
                len(payload),
                OP_BurstReadFile,
                0,
                state.offset,
                payload,
            )
            state.offset += not eof
        elif request.opcode == OP_TerminateSession:
            if state.terminate_started is None:
                state.terminate_started = clock[0]
            if clock[0] - state.terminate_started < 1.25:
                return None
            operation = FTP_OP(request.seq + 1, client.session, OP_Ack, 0, OP_TerminateSession, 0, 0, None)
        else:
            message = f"Unexpected FTP request: {request.opcode}"
            raise AssertionError(message)
        return _ftp_reply_packet(client, operation)

    with (
        patch(
            "ardupilot_methodic_configurator.backend_mavftp.time",
            SimpleNamespace(time=lambda: clock[0], monotonic=lambda: clock[0]),
        ),
        patch("ardupilot_methodic_configurator.backend_flightcontroller_params.create_mavftp", return_value=client),
        patch("ardupilot_methodic_configurator.backend_flightcontroller_params.time_sleep"),
    ):
        client.master.recv_match.side_effect = receive
        downloaded, default_params = params._download_params_via_mavftp(  # pylint: disable=protected-access
            parameter_values_filename=values, parameter_defaults_filename=defaults
        )

    assert downloaded == {"RATE": 12.5}
    assert default_params["RATE"].value == 10.0
    sent_opcodes = [call.args[3][3] for call in client.master.mav.file_transfer_protocol_send.call_args_list]
    assert sent_opcodes.count(OP_BurstReadFile) == 1
    assert sent_opcodes.count(OP_TerminateSession) == 1
    assert clock[0] > params.MAVFTP_GETPARAMS_TIMEOUT


def test_explicit_timeout_still_bounds_a_silent_telemetry_download(slow_serial_mavftp: MAVFTP) -> None:
    """
    Longer automatic timing does not override a caller's short deadline.

    GIVEN: A silent telemetry link and a two-second total timeout
    WHEN: A file download receives no reply
    THEN: The client returns a timeout and clears transfer state
    """
    client = slow_serial_mavftp
    clock = [0.0]

    def receive(**_kwargs: object) -> None:
        clock[0] += 0.25

    with patch(
        "ardupilot_methodic_configurator.backend_mavftp.time",
        SimpleNamespace(time=lambda: clock[0], monotonic=lambda: clock[0]),
    ):
        client.master.recv_match.side_effect = receive
        client.cmd_get(["@PARAM/param.pck"], callback=Mock())
        result = client.process_ftp_reply("getparams", timeout=2.0)

    assert result.error_code == FtpError.RemoteReplyTimeout
    assert client.fh is None
    assert client.op_start is None
    assert client.request_cancelled
    # The transfer deadline plus at most two bounded cleanup attempts.
    assert clock[0] <= 2.25 + 2 * (client.retry_timeout() + 0.25)


@pytest.mark.parametrize("foreign", [False, True])
def test_duplicate_or_foreign_packets_do_not_postpone_telemetry_idle_detection(
    slow_serial_mavftp: MAVFTP, foreign: bool
) -> None:
    """
    Only forward progress on this client's transfer keeps a telemetry download alive.

    GIVEN: A download with one accepted byte followed by duplicates or foreign traffic
    WHEN: More than the idle interval passes without useful data
    THEN: The idle detector still reports silence rather than extending the wait
    """
    client = slow_serial_mavftp
    clock = [0.0]
    with patch(
        "ardupilot_methodic_configurator.backend_mavftp.time",
        SimpleNamespace(time=lambda: clock[0], monotonic=lambda: clock[0]),
    ):
        client.cmd_get(["@PARAM/param.pck"], callback=Mock())
        request = client.last_op
        assert request is not None
        client.mavlink_packet(
            _ftp_reply_packet(
                client, FTP_OP(request.seq + 1, 0, OP_Ack, 4, OP_OpenFileRO, 0, 0, bytearray(struct.pack("<I", 10)))
            )
        )
        clock[0] = 1.0
        assert client.pending_burst_seq is not None
        packet = _ftp_reply_packet(
            client, FTP_OP(client.pending_burst_seq, 0, OP_Ack, 1, OP_BurstReadFile, 0, 0, bytearray(b"x"))
        )
        client.mavlink_packet(packet)
        assert client.last_reply_time == 1.0
        clock[0] = 12.0
        if foreign:
            packet.target_system = 42
        client.mavlink_packet(packet)

        assert client.last_reply_time == 1.0
        assert client._MAVFTP__link_is_idle(clock[0])  # type: ignore[attr-defined] # pylint: disable=protected-access
        assert client.read_total == 1


if __name__ == "__main__":
    unittest.main()
