#!/usr/bin/env python3

"""
Tests for the injected bootloader transport adapter.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2024-2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

import base64
import hashlib
import json
import struct
import sys
import zlib
from collections.abc import Callable
from pathlib import Path
from typing import NamedTuple
from unittest.mock import MagicMock, patch

import pytest
import serial
from serial.tools.list_ports_common import ListPortInfo

from ardupilot_methodic_configurator import backend_flightcontroller_bootloader as bl
from ardupilot_methodic_configurator import data_model_firmware_upload as fw
from ardupilot_methodic_configurator.backend_filesystem_program_settings import ProgramSettings
from ardupilot_methodic_configurator.backend_flightcontroller import FlightController, _BootloaderOnlyRules
from ardupilot_methodic_configurator.backend_flightcontroller_commands import FlightControllerCommands
from ardupilot_methodic_configurator.backend_flightcontroller_connection import FlightControllerConnection
from ardupilot_methodic_configurator.backend_flightcontroller_factory_serial import FakeSerialPortDiscovery
from ardupilot_methodic_configurator.data_model_flightcontroller_info import FlightControllerInfo

# pylint: disable=too-many-instance-attributes,too-few-public-methods,protected-access,too-many-lines


@pytest.fixture(autouse=True)
def isolated_program_settings(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep facade connection persistence away from the developer's settings."""
    monkeypatch.setattr(ProgramSettings, "_user_config_dir", staticmethod(lambda: str(tmp_path)))


def apj(image: bytes, *, extf_image: bytes = b"", **overrides: object) -> bytes:
    desc: dict[str, object] = {
        "board_id": 9,
        "image_size": len(image),
        "image": base64.b64encode(zlib.compress(image)).decode(),
    }
    if extf_image:
        desc.update(
            extf_image_size=len(extf_image),
            extf_image=base64.b64encode(zlib.compress(extf_image)).decode(),
        )
    desc.update(overrides)
    return json.dumps(desc).encode()


def trusted_digest(image: bytes, extf_image: bytes = b"") -> str:
    """Return the independently supplied release digest expected by the facade."""
    return hashlib.sha256(apj(image, extf_image=extf_image)).hexdigest()


@pytest.fixture(autouse=True)
def stable_test_device_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep facade tests independent of the host's actual USB inventory."""
    monkeypatch.setattr(
        "ardupilot_methodic_configurator.backend_flightcontroller.capture_serial_device_identity",
        lambda _device: None,
    )
    monkeypatch.setattr(
        "ardupilot_methodic_configurator.backend_flightcontroller.has_stable_bootloader_device_identity",
        lambda *_args: True,
    )


class FakeBootloaderTransport:
    """Byte-oriented fake with short reads, rev-2 support, and external flash."""

    def __init__(self, *, revision: int = 5, board_id: int = 9, flash_size: int = 2048, extf_size: int = 1024) -> None:
        self.revision = revision
        self.board_id = board_id
        self.flash_size = flash_size
        self.extf_size = extf_size
        self.flash = b""
        self.extf = b""
        self.extf_erase_size: int | None = None
        self.closed = False
        self.rebooted = False
        self.commands: list[bytes] = []
        self.requests: list[bytes] = []
        self._reply = bytearray()
        self._read_offset = 0

    def write(self, data: bytes) -> int:
        assert data.endswith(bl.EOC)
        command, body = data[:1], data[1:-1]
        self.commands.append(command)
        self.requests.append(data)
        sync = bl.INSYNC + bl.OK
        if command == bl.GET_SYNC:
            self._reply.extend(sync)
        elif command == bl.GET_DEVICE:
            values = {
                bl.INFO_BL_REV: self.revision,
                bl.INFO_BOARD_ID: self.board_id,
                bl.INFO_BOARD_REV: 0,
                bl.INFO_FLASH_SIZE: self.flash_size,
                bl.INFO_EXTF_SIZE: self.extf_size,
            }
            self._reply.extend(struct.pack("<I", values[body]) + sync)
        elif command == bl.EXTF_ERASE:
            self.extf_erase_size = struct.unpack("<I", body)[0]
            self.extf = b""
            self._reply.extend(sync + bytes((0, 6, 12, 18, 25, 31, 37, 43, 50, 56, 62, 68, 75, 81, 87, 93, 100)) + sync)
        elif command == bl.EXTF_PROG_MULTI:
            assert body, "external PROG_MULTI request has no length byte"
            assert body[0] == len(body[1:]), "external PROG_MULTI length byte is incorrect"
            self.extf += body[1:]
            self._reply.extend(sync)
        elif command == bl.EXTF_GET_CRC:
            size = struct.unpack("<I", body)[0]
            self._reply.extend(struct.pack("<I", fw.bootloader_crc32(self.extf[:size])) + sync)
        elif command in (bl.CHIP_ERASE, bl.CHIP_FULL_ERASE):
            self.flash = b""
            self._reply.extend(sync)
        elif command == bl.PROG_MULTI:
            assert body, "PROG_MULTI request has no length byte"
            assert body[0] == len(body[1:]), "PROG_MULTI length byte is incorrect"
            self.flash += body[1:]
            self._reply.extend(sync)
        elif command == bl.CHIP_VERIFY:
            self._read_offset = 0
            self._reply.extend(sync)
        elif command == bl.READ_MULTI:
            length = body[0]
            self._reply.extend(self.flash[self._read_offset : self._read_offset + length] + sync)
            self._read_offset += length
        elif command == bl.GET_CRC:
            padded = self.flash + b"\xff" * (self.flash_size - len(self.flash))
            self._reply.extend(struct.pack("<I", fw.bootloader_crc32(padded)) + sync)
        elif command == bl.REBOOT:
            self.rebooted = True
            if self.revision >= 3:
                self._reply.extend(sync)
        return len(data)

    def read(self, size: int = 1) -> bytes:
        # Deliberately emulate short serial reads.
        count = min(size, 2, len(self._reply))
        data = bytes(self._reply[:count])
        del self._reply[:count]
        return data

    def flush(self) -> None:
        pass

    def reset_input_buffer(self) -> None:
        self._reply.clear()

    def close(self) -> None:
        self.closed = True


@pytest.mark.parametrize("revision", [2, 5])
def test_upload_verifies_revision_specific_protocol_and_closes(revision: int) -> None:
    image = fw.parse_apj(apj(b"abc"))
    transport = FakeBootloaderTransport(revision=revision)

    info = bl.BootloaderClient(transport).upload(image, confirmation_requested=lambda *_args: True)

    assert info.protocol_revision == revision
    assert transport.flash == b"abc\xff"
    assert transport.closed
    if revision == 2:
        assert bl.CHIP_VERIFY in transport.commands
        assert bl.GET_CRC not in transport.commands
    else:
        assert bl.GET_CRC in transport.commands
        assert bl.CHIP_VERIFY not in transport.commands


def test_protocol_byte_constants_match_the_bootloader_wire_specification() -> None:
    """Keep the fake transport from masking a protocol-byte renumbering."""
    assert {
        "INSYNC": bl.INSYNC,
        "EOC": bl.EOC,
        "OK": bl.OK,
        "FAILED": bl.FAILED,
        "INVALID": bl.INVALID,
        "BAD_SILICON_REV": bl.BAD_SILICON_REV,
        "GET_SYNC": bl.GET_SYNC,
        "GET_DEVICE": bl.GET_DEVICE,
        "CHIP_ERASE": bl.CHIP_ERASE,
        "CHIP_VERIFY": bl.CHIP_VERIFY,
        "PROG_MULTI": bl.PROG_MULTI,
        "READ_MULTI": bl.READ_MULTI,
        "GET_CRC": bl.GET_CRC,
        "REBOOT": bl.REBOOT,
        "EXTF_ERASE": bl.EXTF_ERASE,
        "EXTF_PROG_MULTI": bl.EXTF_PROG_MULTI,
        "EXTF_GET_CRC": bl.EXTF_GET_CRC,
        "CHIP_FULL_ERASE": bl.CHIP_FULL_ERASE,
        "INFO_BL_REV": bl.INFO_BL_REV,
        "INFO_BOARD_ID": bl.INFO_BOARD_ID,
        "INFO_BOARD_REV": bl.INFO_BOARD_REV,
        "INFO_FLASH_SIZE": bl.INFO_FLASH_SIZE,
        "INFO_EXTF_SIZE": bl.INFO_EXTF_SIZE,
    } == {
        "INSYNC": b"\x12",
        "EOC": b"\x20",
        "OK": b"\x10",
        "FAILED": b"\x11",
        "INVALID": b"\x13",
        "BAD_SILICON_REV": b"\x14",
        "GET_SYNC": b"\x21",
        "GET_DEVICE": b"\x22",
        "CHIP_ERASE": b"\x23",
        "CHIP_VERIFY": b"\x24",
        "PROG_MULTI": b"\x27",
        "READ_MULTI": b"\x28",
        "GET_CRC": b"\x29",
        "REBOOT": b"\x30",
        "EXTF_ERASE": b"\x34",
        "EXTF_PROG_MULTI": b"\x35",
        "EXTF_GET_CRC": b"\x37",
        "CHIP_FULL_ERASE": b"\x40",
        "INFO_BL_REV": b"\x01",
        "INFO_BOARD_ID": b"\x02",
        "INFO_BOARD_REV": b"\x03",
        "INFO_FLASH_SIZE": b"\x04",
        "INFO_EXTF_SIZE": b"\x06",
    }


def test_encode_chip_erase_preserves_the_requested_erase_mode() -> None:
    assert bl.encode_chip_erase() == b"\x23\x20"
    assert bl.encode_chip_erase(full=True) == b"\x40\x20"


@pytest.mark.parametrize(
    ("encode", "expected"),
    [
        (bl.encode_get_sync, b"\x21\x20"),
        (lambda: bl.encode_get_device(bl.INFO_BL_REV), b"\x22\x01\x20"),
        (bl.encode_chip_verify, b"\x24\x20"),
        (lambda: bl.encode_prog_multi(b"\x01\x02\x03\x04"), b"\x27\x04\x01\x02\x03\x04\x20"),
        (lambda: bl.encode_extf_prog_multi(b"\x01\x02\x03\x04"), b"\x35\x04\x01\x02\x03\x04\x20"),
        (lambda: bl.encode_read_multi(4), b"\x28\x04\x20"),
        (lambda: bl.encode_extf_erase(0x01020304), b"\x34\x04\x03\x02\x01\x20"),
        (lambda: bl.encode_extf_get_crc(0x01020304), b"\x37\x04\x03\x02\x01\x20"),
        (bl.encode_get_crc, b"\x29\x20"),
        (bl.encode_reboot, b"\x30\x20"),
    ],
)
def test_encoder_emits_the_bootloader_wire_format(encode: Callable[[], bytes], expected: bytes) -> None:
    """
    Each command uses the byte layout expected by AP_Bootloader.

    GIVEN: A command encoder and a representative request
    WHEN: The request is encoded
    THEN: Its bytes match the independent bootloader wire specification
    """
    assert encode() == expected


def test_bootloader_helpers_preserve_recovery_guidance_and_ignore_display_failures() -> None:
    """
    Recovery formatting handles OS and ordinary exceptions without breaking progress reporting.

    GIVEN: OS and ordinary exceptions plus a callback that raises during progress reporting.
    WHEN: Recovery text is appended and progress is reported.
    THEN: Guidance is preserved and callback failures do not escape.
    """
    os_error = OSError(5, "input/output error")
    bl._append_recovery_message(os_error, "power-cycle the board")
    assert "power-cycle the board" in str(os_error)

    ordinary_error = RuntimeError()
    bl._append_recovery_message(ordinary_error, "retry the connection")
    assert ordinary_error.args == ("retry the connection",)

    failing_callback = MagicMock(side_effect=RuntimeError("window was closed"))
    bl.report_progress_safely(failing_callback, fw.UploadStage.PROGRAMMING, 1, 2)
    failing_callback.assert_called_once_with(fw.UploadStage.PROGRAMMING, 1, 2)
    bl.report_progress_safely(None, fw.UploadStage.PROGRAMMING, 1, 2)


@pytest.mark.parametrize(
    ("reply", "message"),
    [
        (b"\x12", "short reply"),
        (b"??", "expected INSYNC"),
        (bl.INSYNC + bl.FAILED, "OPERATION FAILED"),
        (bl.INSYNC + b"x", "unexpected status"),
    ],
)
def test_sync_decoder_rejects_malformed_replies(reply: bytes, message: str) -> None:
    """
    Malformed bootloader synchronization replies fail with a protocol error.

    GIVEN: A reply that is short, has the wrong INSYNC byte, or reports failure.
    WHEN: The reply is decoded.
    THEN: A protocol error explains why the reply is invalid.
    """
    with pytest.raises(bl.BootloaderProtocolError, match=message):
        bl.decode_sync(reply)


@pytest.mark.parametrize(
    ("chunk", "message"),
    [
        (b"", "PROG_MULTI chunk"),
        (b"123", "PROG_MULTI chunk"),
        (b"x" * (bl.PROG_MULTI_MAX + 4), "PROG_MULTI chunk"),
    ],
)
def test_program_multi_encoder_rejects_invalid_chunk_sizes(chunk: bytes, message: str) -> None:
    """
    Program commands reject image chunks outside the supported sizes.

    GIVEN: An empty, misaligned, or oversized image chunk.
    WHEN: A PROG_MULTI command is encoded.
    THEN: The encoder raises a size validation error.
    """
    with pytest.raises(ValueError, match=message):
        bl.encode_prog_multi(chunk)


@pytest.mark.parametrize("length", [0, bl.READ_MULTI_MAX + 1])
def test_read_multi_encoder_rejects_invalid_lengths(length: int) -> None:
    """
    Read commands reject lengths outside the supported range.

    GIVEN: A zero or greater-than-maximum read length.
    WHEN: A READ_MULTI command is encoded.
    THEN: The encoder raises a size validation error.
    """
    with pytest.raises(ValueError, match="READ_MULTI length"):
        bl.encode_read_multi(length)


def test_uint32_decoder_rejects_incomplete_words() -> None:
    """
    A 32-bit response must contain a complete word.

    GIVEN: A response containing fewer than four bytes.
    WHEN: It is decoded as a 32-bit integer.
    THEN: The decoder raises a protocol error.
    """
    with pytest.raises(bl.BootloaderProtocolError, match="4 bytes"):
        bl.decode_uint32(b"\x01")


def test_external_flash_erase_encoder_rejects_invalid_size() -> None:
    """
    External flash erase commands require a valid size.

    GIVEN: An external flash erase request with a zero size.
    WHEN: The command is encoded.
    THEN: The encoder raises a value error.
    """
    with pytest.raises(ValueError, match="external flash size"):
        bl.encode_extf_erase(0)


def test_serial_identity_capture_and_resolution_require_a_unique_device(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    A serial identity can be captured, but unavailable or ambiguous matches fail closed.

    GIVEN: A serial port with stable USB attributes and then an absent port.
    WHEN: Identity is captured and a bootloader port is resolved.
    THEN: Stable metadata is returned and a missing match raises OSError.
    """
    port = MagicMock()
    port.device = "COM7"
    port.location = "1-2.3:1.0"
    port.serial_number = "ABC123"
    port.interface = "0"
    monkeypatch.setattr(bl.serial.tools.list_ports, "comports", lambda: [port])

    identity = bl.capture_serial_device_identity("COM7")
    assert identity == bl.SerialDeviceIdentity("1-2.3:1.0", "ABC123", "0")
    assert bl.has_stable_bootloader_device_identity("COM7", identity)
    assert bl._physical_usb_location("1-2.3:1.0") == "1-2.3"

    monkeypatch.setattr(bl.serial.tools.list_ports, "comports", list)
    assert bl.capture_serial_device_identity("not-present") is None
    with pytest.raises(OSError, match="cannot uniquely locate"):
        bl.resolve_bootloader_device("COM7", bl.SerialDeviceIdentity())


def test_restore_transport_timeout_ignores_read_only_transport_properties() -> None:
    """
    A third-party transport with read-only timeout properties remains usable.

    GIVEN: A transport whose timeout properties reject assignments.
    WHEN: The normal timeout values are restored.
    THEN: The helper tolerates the unsupported properties.
    """

    class ReadOnlyTimeoutTransport:
        """Transport whose timeout attributes reject updates."""

        @property
        def timeout(self) -> float:
            return 0.0

        @timeout.setter
        def timeout(self, _value: float) -> None:
            message = "read-only timeout"
            raise OSError(message)

        @property
        def write_timeout(self) -> float:
            return 0.0

        @write_timeout.setter
        def write_timeout(self, _value: float) -> None:
            message = "read-only write timeout"
            raise ValueError(message)

    bl._restore_transport_timeout(ReadOnlyTimeoutTransport(), 2.0)


def test_apj_reader_rejects_oversized_and_unreadable_descriptors(tmp_path: Path) -> None:
    """
    APJ loading bounds descriptor reads and turns filesystem errors into typed failures.

    GIVEN: Oversized metadata, an unreadable file, or an oversized read result.
    WHEN: The APJ reader loads each descriptor.
    THEN: It raises FirmwareFileError without parsing unbounded input.
    """
    oversized = MagicMock()
    oversized.suffix = ".apj"
    oversized.stat.return_value.st_size = bl.MAX_APJ_DESCRIPTOR_SIZE + 1
    with pytest.raises(fw.FirmwareFileError, match="exceeds"):
        bl.load_apj(oversized)

    missing = tmp_path / "missing.apj"
    with pytest.raises(fw.FirmwareFileError, match="cannot read"):
        bl.load_apj(missing)

    oversized.stat.return_value.st_size = 0
    oversized.open.return_value.__enter__.return_value.read.return_value = b"12345"
    with patch.object(bl, "MAX_APJ_DESCRIPTOR_SIZE", 4), pytest.raises(fw.FirmwareFileError, match="exceeds"):
        bl.load_apj(oversized)


def test_backend_requires_confirmation_and_valid_retry_count() -> None:
    """
    The serial adapter refuses an unconfirmed write or a zero-attempt retry policy.

    GIVEN: An upload without a confirmation callback and a backend with no open attempts.
    WHEN: The upload or discovery policy is validated.
    THEN: The backend raises the appropriate typed or value error.
    """
    image = fw.parse_apj(apj(b"abcd"))
    backend = bl.FlightControllerBootloaderBackend("COM7", 115200, serial_factory=MagicMock())
    with pytest.raises(fw.FirmwareConfirmationError, match="explicit confirmation"):
        backend.upload(image)

    no_retries = bl.FlightControllerBootloaderBackend("COM7", 115200, open_retries=0)
    with pytest.raises(ValueError, match="retries must be at least one"):
        no_retries._wait_for_bootloader()


def test_real_serial_transport_uses_bounded_read_and_write_timeouts() -> None:
    """
    The hardware transport applies the same finite timeout to reads and writes.

    GIVEN: A serial device, baudrate, and finite transport timeout.
    WHEN: The transport factory opens the device.
    THEN: Both read and write timeouts use the supplied bound.
    """
    transport = MagicMock()
    with patch.object(bl.serial, "Serial", return_value=transport) as serial_open:
        assert bl.open_serial_transport("COM7", 115200, 1.5) is transport
    serial_open.assert_called_once_with("COM7", 115200, timeout=1.5, write_timeout=1.5, exclusive=True)


def test_revision_two_readback_mismatch_and_post_confirmation_cancellation_stop_the_upload() -> None:
    """
    A failed readback or cancellation before erase prevents the flash from proceeding.

    GIVEN: A mismatched readback and a user cancellation after confirmation.
    WHEN: The revision two verifier or upload client handles those events.
    THEN: The upload fails before programming and the transport is closed safely.
    """
    image = fw.parse_apj(apj(b"expected"))
    readback_client = bl.BootloaderClient(FakeBootloaderTransport())
    with (
        patch.object(readback_client, "_command", return_value=b"mismatch"),
        pytest.raises(bl.BootloaderProtocolError, match="read-back verification failed"),
    ):
        readback_client._verify_v2(image)

    transport = FakeBootloaderTransport(revision=2)
    client = bl.BootloaderClient(transport)
    cancellation_states = iter((False, True))
    with pytest.raises(fw.FirmwareUploadCancelledError, match="cancelled before erase"):
        client.upload(
            image,
            bootloader=fw.BootloaderInfo(2, 9, 0, 2048),
            cancellation_requested=lambda: next(cancellation_states),
            confirmation_requested=lambda *_args: True,
        )
    assert transport.closed
    assert not transport.flash


def test_v2_verification_uses_the_read_chunk_limit(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    Legacy read-back verification uses the bootloader's read limit independently.

    GIVEN: Program and read commands have different protocol chunk limits
    WHEN: A revision-two image is verified after programming
    THEN: Read-back requests stay within the read-command limit
    """
    monkeypatch.setattr(bl, "PROG_MULTI_MAX", 252)
    monkeypatch.setattr(bl, "READ_MULTI_MAX", 64)
    image = fw.parse_apj(apj(bytes(range(100)), board_id=9))

    transport = FakeBootloaderTransport(revision=2)
    info = bl.BootloaderClient(transport).upload(image, confirmation_requested=lambda *_args: True)

    assert info.protocol_revision == 2
    read_requests = [request for request in transport.requests if request[:1] == bl.READ_MULTI]
    assert [request[1] for request in read_requests] == [64, 36]
    assert all(request[2:] == bl.EOC for request in read_requests)


def test_identify_resets_stale_bytes_before_old_bootloader_fallback() -> None:
    """
    Old bootloader fallback synchronization starts with a clean input buffer.

    GIVEN: The optional external-flash query leaves a stale response on the serial input
    WHEN: The client falls back after the query fails
    THEN: The stale bytes are cleared before fallback synchronization and identification succeeds
    """

    class OldBootloaderTransport(FakeBootloaderTransport):
        """Leave stale bytes after rejecting the external-flash query."""

        def __init__(self) -> None:
            super().__init__(revision=2)
            self.reset_count = 0

        def write(self, data: bytes) -> int:
            if data[:1] == bl.GET_DEVICE and data[1:-1] == bl.INFO_EXTF_SIZE:
                self._reply.extend(bl.INVALID + b"old")
                return len(data)
            return super().write(data)

        def read(self, size: int = 1) -> bytes:
            if not self._reply:
                msg = "old bootloader rejected external-flash query"
                raise OSError(msg)
            return super().read(size)

        def reset_input_buffer(self) -> None:
            self.reset_count += 1
            super().reset_input_buffer()

    transport = OldBootloaderTransport()

    info = bl.BootloaderClient(transport).identify()

    assert info == bl.BootloaderInfo(protocol_revision=2, board_id=9, board_revision=0, flash_size=2048, extf_size=0)
    assert transport.reset_count == 2


def test_discovery_recovers_from_old_bootloader_rejecting_extf_query_on_a_used_deadline() -> None:
    """
    Old-bootloader external-flash rejection does not poison the discovery deadline.

    GIVEN: A pre-2021 bootloader rejects the optional external-flash query with a
        short INSYNC/INVALID reply, spinning the shared identification deadline to
        exhaustion before the query read times out
    WHEN: Firmware is uploaded through the backend discovery path with a bounded clock
    THEN: The fallback resync and the remaining identity queries run on a fresh
        deadline, so identification succeeds and the board reports no external flash
    """

    class OldBootloaderDiscoveryTransport(FakeBootloaderTransport):
        """Reject the external-flash query with a short reply, then behave normally."""

        def __init__(self) -> None:
            super().__init__(revision=5, extf_size=0)
            self.extf_query_rejected = False

        def write(self, data: bytes) -> int:
            command, body = data[:1], data[1:-1]
            if command == bl.GET_DEVICE and body == bl.INFO_EXTF_SIZE:
                # Two bytes where four payload bytes are expected: _read_exact(4)
                # then spins on empty reads until the deadline, mimicking a board
                # whose bootloader predates PROTO_DEVICE_EXTF_SIZE.
                self.commands.append(command)
                self.requests.append(data)
                self._reply.extend(bl.INSYNC + bl.INVALID)
                self.extf_query_rejected = True
                return len(data)
            return super().write(data)

    transport = OldBootloaderDiscoveryTransport()
    now = [0.0]
    backend = bl.FlightControllerBootloaderBackend(
        "COM7",
        115200,
        timeout=0.1,
        serial_factory=lambda *_args: transport,
        clock=lambda: now[0],
        sleep=lambda dt: now.__setitem__(0, round(now[0] + dt, 6)),
    )

    info = backend.upload(fw.parse_apj(apj(b"abcd", board_id=9)), confirmation_requested=lambda *_args: True)

    assert transport.extf_query_rejected
    assert info.protocol_revision == 5
    assert info.extf_size == 0


def test_discovery_does_not_continue_after_legacy_fallback_exceeds_global_deadline() -> None:
    """
    Legacy-query recovery must not allow a late bootloader into the upload path.

    GIVEN: Discovery has only one second left when a legacy bootloader is opened
        and its rejected external-flash query consumes that remaining second
    WHEN: The fallback identity queries finish after the global discovery deadline
    THEN: The held bootloader is rebooted and the upload is rejected
    """
    now = [0.0]
    attempts = 0

    class SlowLegacyBootloaderTransport(FakeBootloaderTransport):
        """Reject the optional query and answer the remaining identity queries slowly."""

        def write(self, data: bytes) -> int:
            command, body = data[:1], data[1:-1]
            if command == bl.GET_DEVICE and body == bl.INFO_EXTF_SIZE:
                self.commands.append(command)
                self.requests.append(data)
                self._reply.extend(bl.INSYNC + bl.INVALID)
                return len(data)
            return super().write(data)

        def read(self, size: int = 1) -> bytes:
            if self.requests and self.requests[-1][:1] == bl.GET_DEVICE:
                body = self.requests[-1][1:-1]
                if body in {bl.INFO_BOARD_ID, bl.INFO_BOARD_REV, bl.INFO_FLASH_SIZE} and self._reply:
                    now[0] += 0.1
            return super().read(size)

    transport = SlowLegacyBootloaderTransport(revision=5, extf_size=0)

    def open_transport(*_args: object) -> bl.BootloaderTransport:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            msg = "bootloader port has not appeared yet"
            raise OSError(msg)
        return transport

    backend = bl.FlightControllerBootloaderBackend(
        "COM7",
        115200,
        serial_factory=open_transport,
        open_retries=2,
        timeout=2.0,
        retry_delay=14.0,
        clock=lambda: now[0],
        sleep=lambda delay: now.__setitem__(0, now[0] + delay),
    )

    with pytest.raises(fw.BootloaderProtocolError, match="discovery deadline"):
        backend.upload(fw.parse_apj(apj(b"abcd")), confirmation_requested=lambda *_args: True)

    assert attempts == 2
    assert now[0] > bl.BOOTLOADER_ENUMERATION_TIMEOUT
    assert transport.rebooted
    assert transport.flash == b""


def test_uploads_and_verifies_external_flash() -> None:
    """
    External-flash erase accepts progress bytes that overlap protocol markers.

    GIVEN: The bootloader reports a monotonic erase-progress ramp containing 18%
    WHEN: An APJ with an external image is uploaded
    THEN: The client consumes progress and waits for the final INSYNC/OK response
    """
    image = fw.parse_apj(apj(b"abcd", extf_image=b"ext"))
    transport = FakeBootloaderTransport()

    bl.BootloaderClient(transport).upload(image, confirmation_requested=lambda *_args: True)

    assert transport.extf == b"ext\xff"
    assert transport.extf_erase_size == image.metadata.extf_image_size
    assert transport.closed
    assert transport.requests == [
        bl.encode_get_sync(),
        bl.encode_get_device(bl.INFO_BL_REV),
        bl.encode_get_device(bl.INFO_EXTF_SIZE),
        bl.encode_get_device(bl.INFO_BOARD_ID),
        bl.encode_get_device(bl.INFO_BOARD_REV),
        bl.encode_get_device(bl.INFO_FLASH_SIZE),
        bl.encode_extf_erase(image.metadata.extf_image_size),
        bl.encode_extf_prog_multi(image.extf_image[0 : bl.PROG_MULTI_MAX]),
        bl.encode_extf_get_crc(image.metadata.extf_image_size),
        bl.encode_chip_erase(),
        bl.encode_prog_multi(image.image),
        bl.encode_get_crc(),
        bl.encode_reboot(),
    ]
    for request in transport.requests:
        if request[:1] in {bl.PROG_MULTI, bl.EXTF_PROG_MULTI}:
            assert request[1] == len(request[2:-1])


def test_upload_splits_internal_and_external_payloads_at_the_protocol_boundary() -> None:
    """
    Both flash regions use complete, word-aligned protocol chunks.

    GIVEN: Each APJ payload is one byte larger than the maximum bootloader chunk
    WHEN: The client uploads and verifies both regions
    THEN: Each region is sent as a maximum chunk followed by a padded four-byte chunk
    """
    internal = bytes(range(253))
    external = bytes(reversed(range(253)))
    image = fw.parse_apj(apj(internal, extf_image=external))
    transport = FakeBootloaderTransport()

    bl.BootloaderClient(transport).upload(image, confirmation_requested=lambda *_args: True)

    internal_requests = [request for request in transport.requests if request[:1] == bl.PROG_MULTI]
    external_requests = [request for request in transport.requests if request[:1] == bl.EXTF_PROG_MULTI]
    assert [request[1] for request in internal_requests] == [252, 4]
    assert [request[1] for request in external_requests] == [252, 4]
    assert [request[2:-1] for request in internal_requests] == [internal[:252], internal[252:] + b"\xff\xff\xff"]
    assert [request[2:-1] for request in external_requests] == [external[:252], external[252:] + b"\xff\xff\xff"]
    assert transport.flash == internal + b"\xff\xff\xff"
    assert transport.extf == external + b"\xff\xff\xff"


def test_external_crc_mismatch_rejects_the_upload() -> None:
    """A bad external-flash CRC must not be accepted after programming."""

    class BadExternalCrcTransport(FakeBootloaderTransport):
        """Return an incorrect CRC after external-flash programming."""

        def write(self, data: bytes) -> int:
            if data[:1] == bl.EXTF_GET_CRC:
                self._reply.extend(struct.pack("<I", 0) + bl.INSYNC + bl.OK)
                return len(data)
            return super().write(data)

    with pytest.raises(fw.BootloaderProtocolError, match="external firmware CRC") as error:
        bl.BootloaderClient(BadExternalCrcTransport()).upload(
            fw.parse_apj(apj(b"abcd", extf_image=b"external")), confirmation_requested=lambda *_args: True
        )

    assert error.value.stage == fw.UploadStage.VERIFYING.value


def test_external_erase_rejects_regressing_progress() -> None:
    class RegressingEraseTransport(FakeBootloaderTransport):
        """Reports external erase progress that moves backwards."""

        def write(self, data: bytes) -> int:
            if data[:1] == bl.EXTF_ERASE:
                self._reply.extend(bl.INSYNC + bl.OK + bytes((10, 20, 19)))
                return len(data)
            return super().write(data)

    client = bl.BootloaderClient(RegressingEraseTransport())

    with pytest.raises(fw.BootloaderProtocolError, match="regressed"):
        client._erase_external(3)


def test_external_erase_rejects_progress_above_one_hundred() -> None:
    """An impossible erase percentage is a protocol error, not completion."""

    class InvalidProgressTransport(FakeBootloaderTransport):
        """Reports an external erase percentage outside the protocol range."""

        def write(self, data: bytes) -> int:
            if data[:1] == bl.EXTF_ERASE:
                self._reply.extend(bl.INSYNC + bl.OK + bytes((101,)))
                return len(data)
            return super().write(data)

    with pytest.raises(fw.BootloaderProtocolError, match="invalid external-flash erase progress"):
        bl.BootloaderClient(InvalidProgressTransport())._erase_external(3)


def test_external_erase_does_not_accept_a_premature_final_status() -> None:
    """The final INSYNC marker is valid only after erase progress reaches the completion threshold."""

    class PrematureCompletionTransport(FakeBootloaderTransport):
        """Places a final status marker before the erase is nearly complete."""

        def write(self, data: bytes) -> int:
            if data[:1] == bl.EXTF_ERASE:
                self._reply.extend(bl.INSYNC + bl.OK + bytes((10,)) + bl.INSYNC + bl.OK)
                return len(data)
            return super().write(data)

    with pytest.raises(fw.BootloaderProtocolError, match="regressed"):
        bl.BootloaderClient(PrematureCompletionTransport())._erase_external(3)


def test_external_erase_reports_a_failed_final_status() -> None:
    """A final external erase failure is not mistaken for successful completion."""

    class FailedEraseTransport(FakeBootloaderTransport):
        """Reports a failed final erase acknowledgement after reaching 100%."""

        def write(self, data: bytes) -> int:
            if data[:1] == bl.EXTF_ERASE:
                self._reply.extend(bl.INSYNC + bl.OK + bytes((100,)) + bl.INSYNC + bl.FAILED)
                return len(data)
            return super().write(data)

    with pytest.raises(fw.BootloaderProtocolError, match="OPERATION FAILED"):
        bl.BootloaderClient(FailedEraseTransport())._erase_external(3)


def test_stalled_external_erase_times_out_without_rebooting_after_erase() -> None:
    class StalledEraseTransport(FakeBootloaderTransport):
        """Stops reporting progress after starting an external erase."""

        def write(self, data: bytes) -> int:
            if data[:1] == bl.EXTF_ERASE:
                self._reply.extend(bl.INSYNC + bl.OK + b"\x00")
                return len(data)
            return super().write(data)

    now = 0.0

    def clock() -> float:
        nonlocal now
        now += 0.25
        return now

    image = fw.parse_apj(apj(b"abcd", extf_image=b"ext"))
    transport = StalledEraseTransport()

    with pytest.raises(fw.BootloaderProtocolError, match="timeout waiting"):
        bl.BootloaderClient(transport, clock=clock).upload(image, confirmation_requested=lambda *_args: True)

    assert not transport.rebooted


@pytest.mark.timeout(5)
def test_external_erase_times_out_when_progress_never_advances() -> None:
    """Repeated progress bytes must not keep a stalled erase alive indefinitely."""

    class RepeatingProgressTransport(FakeBootloaderTransport):
        """Reports 1% forever after acknowledging the erase command."""

        def __init__(self) -> None:
            super().__init__()
            self.erasing = False

        def write(self, data: bytes) -> int:
            if data[:1] == bl.EXTF_ERASE:
                self.erasing = True
                self._reply.extend(bl.INSYNC + bl.OK)
                return len(data)
            return super().write(data)

        def read(self, size: int = 1) -> bytes:
            reply = super().read(size)
            return reply or (b"\x01" if self.erasing else b"")

    now = 0.0

    def clock() -> float:
        nonlocal now
        now += 0.25
        return now

    with pytest.raises(fw.BootloaderProtocolError, match="timeout waiting"):
        bl.BootloaderClient(RepeatingProgressTransport(), clock=clock)._erase_external(3)


def test_external_erase_refreshes_deadline_only_when_progress_advances() -> None:
    """A progressing erase may exceed 20 seconds, but each advance refreshes inactivity timeout."""

    class SlowProgressTransport:
        """Deliver one erase-progress byte every two simulated seconds."""

        def __init__(self) -> None:
            self.now = 0.0
            self.reply = bytearray()

        def write(self, data: bytes) -> int:
            assert data[:1] == bl.EXTF_ERASE
            self.reply.extend(bl.INSYNC + bl.OK + bytes(range(0, 101, 10)) + bl.INSYNC + bl.OK)
            return len(data)

        def flush(self) -> None:
            pass

        def read(self, size: int = 1) -> bytes:
            self.now += 2.0
            count = min(1, size, len(self.reply))
            data = bytes(self.reply[:count])
            del self.reply[:count]
            return data

    transport = SlowProgressTransport()
    bl.BootloaderClient(transport, timeout=10.0, clock=lambda: transport.now)._erase_external(3)

    assert transport.now > bl.ERASE_TIMEOUT


def test_external_only_upload_does_not_touch_internal_flash() -> None:
    """External-only firmware skips internal erase, programming, and verification."""
    image = fw.parse_apj(apj(b"", extf_image=b"external"))
    transport = FakeBootloaderTransport()

    bl.BootloaderClient(transport).upload(image, confirmation_requested=lambda *_args: True)

    assert transport.flash == b""
    assert transport.extf == b"external"
    assert transport.closed
    assert not any(
        command in {bl.CHIP_ERASE, bl.CHIP_FULL_ERASE, bl.PROG_MULTI, bl.CHIP_VERIFY, bl.READ_MULTI, bl.GET_CRC}
        for command in transport.commands
    )


def test_upload_reports_each_external_and_internal_region_in_order() -> None:
    """
    Progress distinguishes the two flash regions and their verification phases.

    GIVEN: An APJ contains both external and internal firmware regions
    WHEN: The bootloader uploads and verifies the APJ
    THEN: Measured erase progress and completed regions accumulate across both regions
    """
    events: list[tuple[bl.UploadStage, int, int]] = []
    transport = FakeBootloaderTransport()

    bl.BootloaderClient(transport).upload(
        fw.parse_apj(apj(b"abcd", extf_image=b"ext")),
        confirmation_requested=lambda *_args: True,
        progress_callback=lambda stage, done, total: events.append((stage, done, total)),
    )

    assert events == [
        (fw.UploadStage.IDENTIFYING, 0, 1),
        (fw.UploadStage.IDENTIFYING, 1, 1),
        (fw.UploadStage.AWAITING_CONFIRMATION, 0, 1),
        (fw.UploadStage.AWAITING_CONFIRMATION, 1, 1),
        *[
            (fw.UploadStage.ERASING, completed, 101)
            for completed in (0, 6, 12, 18, 25, 31, 37, 43, 50, 56, 62, 68, 75, 81, 87, 93, 99, 100)
        ],
        (fw.UploadStage.PROGRAMMING, 0, 2),
        (fw.UploadStage.PROGRAMMING, 1, 2),
        (fw.UploadStage.VERIFYING, 0, 0),
        (fw.UploadStage.VERIFYING, 1, 2),
        (fw.UploadStage.ERASING, 100, 0),
        (fw.UploadStage.ERASING, 101, 101),
        (fw.UploadStage.PROGRAMMING, 1, 2),
        (fw.UploadStage.PROGRAMMING, 2, 2),
        (fw.UploadStage.VERIFYING, 1, 0),
        (fw.UploadStage.VERIFYING, 2, 2),
        (fw.UploadStage.REBOOTING, 0, 1),
        (fw.UploadStage.REBOOTING, 1, 1),
    ]
    assert transport.flash == b"abcd"
    assert transport.extf == b"ext\xff"
    assert transport.rebooted
    assert transport.closed


def test_revision_two_verification_reports_each_checked_readback_chunk() -> None:
    """Verified READ_MULTI replies move the verify bar only after bytes match."""
    events: list[tuple[bl.UploadStage, int, int]] = []
    image = fw.parse_apj(apj(bytes(range(256)) * 2))

    bl.BootloaderClient(FakeBootloaderTransport(revision=2)).upload(
        image,
        confirmation_requested=lambda *_args: True,
        progress_callback=lambda stage, done, total: events.append((stage, done, total)),
    )

    verify = [(done, total) for stage, done, total in events if stage == fw.UploadStage.VERIFYING]
    assert verify == [(0, 3), (1, 3), (2, 3), (3, 3), (3, 3)]


def test_upload_survives_progress_callback_failures() -> None:
    """A presentation callback failure cannot interrupt a verified flash."""
    transport = FakeBootloaderTransport()

    def broken_progress(*_args: object) -> None:
        msg = "progress UI failed"
        raise RuntimeError(msg)

    bl.BootloaderClient(transport).upload(
        fw.parse_apj(apj(b"abcd")),
        confirmation_requested=lambda *_args: True,
        progress_callback=broken_progress,
    )

    assert transport.flash == b"abcd"
    assert transport.rebooted
    assert transport.closed


def test_failed_upload_still_closes_transport() -> None:
    image = fw.parse_apj(apj(b"abcd"))
    transport = FakeBootloaderTransport(flash_size=0)

    with pytest.raises(fw.FirmwareCompatibilityError, match="exceeds flash"):
        bl.BootloaderClient(transport).upload(image, confirmation_requested=lambda *_args: True)
    assert transport.closed


def test_read_timeout_is_bounded_even_when_serial_keeps_returning_empty_reads() -> None:
    class EmptyReadTransport(FakeBootloaderTransport):
        """Transport that simulates a serial port timing out without a response."""

        reads = 0

        def read(self, size: int = 1) -> bytes:
            self.reads += 1
            return b""

    transport = EmptyReadTransport()
    clock_values = iter([0.0, 0.5, 1.0])
    client = bl.BootloaderClient(transport, timeout=1.0, clock=lambda: next(clock_values))

    with pytest.raises(fw.BootloaderProtocolError, match="timeout waiting"):
        client._read_exact(1)  # Exercise the transport deadline directly.

    assert transport.reads == 1


def test_client_uses_injected_sleep_for_empty_nonblocking_reads() -> None:
    """The read-loop yield is deterministic and does not need a module monkeypatch."""

    class EmptyReadTransport(FakeBootloaderTransport):
        """Return empty reads to exercise the injected yield function."""

        def read(self, size: int = 1) -> bytes:
            return b""

    sleeps: list[float] = []
    clock_values = iter([0.0, 0.0, 0.5, 1.0])
    client = bl.BootloaderClient(EmptyReadTransport(), timeout=1.0, clock=lambda: next(clock_values), sleep=sleeps.append)

    with pytest.raises(fw.BootloaderProtocolError, match="timeout waiting"):
        client._read_exact(1)

    assert sleeps == [0.01]


def test_backend_passes_its_injected_sleep_to_the_bootloader_client() -> None:
    """
    Bootloader discovery keeps the client's nonblocking-read yield injectable.

    GIVEN: Opening the bootloader succeeds but its first read is empty
    WHEN: The backend uploads firmware with an injected sleep function
    THEN: The bootloader client uses that function rather than module-global sleep
    """

    class EmptyOnceTransport(FakeBootloaderTransport):
        """Return one empty read before providing the bootloader response."""

        empty_reads = 1

        def read(self, size: int = 1) -> bytes:
            if self.empty_reads:
                self.empty_reads -= 1
                return b""
            return super().read(size)

    sleeps: list[float] = []
    backend = bl.FlightControllerBootloaderBackend(
        "COM7",
        115200,
        serial_factory=lambda *_args: EmptyOnceTransport(),
        sleep=sleeps.append,
    )

    backend.upload(fw.parse_apj(apj(b"abcd")), confirmation_requested=lambda *_args: True)

    assert sleeps == [0.01]


@pytest.mark.parametrize(
    ("operation", "error_type", "message"),
    [
        ("write", OSError, "transport write failed"),
        ("read", serial.SerialException, "transport read failed"),
        ("read", OSError, "transport read failed"),
        ("flush", serial.SerialException, "transport write failed"),
        ("reset", OSError, "cannot clear bootloader serial input"),
        ("reset", serial.SerialException, "cannot clear bootloader serial input"),
    ],
)
def test_transport_errors_are_converted_to_typed_protocol_errors(
    operation: str, error_type: type[Exception], message: str
) -> None:
    """Serial-layer failures must not escape as untyped transport exceptions."""

    class FailingTransport:
        """Raise the selected serial failure from one transport operation."""

        def write(self, _data: bytes) -> int:
            if operation == "write":
                msg = "transport failed"
                raise error_type(msg)
            return 0

        def read(self, _size: int = 1) -> bytes:
            if operation == "read":
                msg = "transport failed"
                raise error_type(msg)
            return b""

        def flush(self) -> None:
            if operation == "flush":
                msg = "transport failed"
                raise error_type(msg)

        def reset_input_buffer(self) -> None:
            if operation == "reset":
                msg = "transport failed"
                raise error_type(msg)

        def close(self) -> None:
            pass

    client = bl.BootloaderClient(FailingTransport(), sleep=lambda _delay: None)
    action = {
        "write": lambda: client._write(bl.encode_get_sync()),
        "read": lambda: client._read_exact(1),
        "flush": lambda: client._write(bl.encode_get_sync()),
        "reset": client._reset_input_buffer,
    }[operation]

    with pytest.raises(fw.BootloaderProtocolError, match=message):
        action()


@pytest.mark.parametrize(
    ("operation", "reply_size"),
    [
        ("get_sync", 0),
        ("get_device", 4),
        ("chip_erase", 0),
        ("full_erase", 0),
        ("chip_verify", 0),
        ("prog_multi", 0),
        ("extf_prog_multi", 0),
        ("extf_erase", 0),
        ("read_multi", 4),
        ("get_crc", 4),
        ("extf_get_crc", 4),
        ("reboot", 0),
    ],
)
def test_each_bootloader_command_rejects_a_failed_status(operation: str, reply_size: int) -> None:
    """Every command path propagates a failed bootloader status as a typed error."""

    class FailedStatusTransport:
        """Return a failed status for any command while preserving expected reply lengths."""

        def __init__(self) -> None:
            self.reply = bytearray()

        def write(self, data: bytes) -> int:
            command = data[:1]
            if command in {bl.GET_DEVICE, bl.READ_MULTI, bl.GET_CRC, bl.EXTF_GET_CRC}:
                self.reply.extend(b"\x00" * 4)
            self.reply.extend(bl.INSYNC + bl.FAILED)
            return len(data)

        def read(self, size: int = 1) -> bytes:
            data = bytes(self.reply[:size])
            del self.reply[:size]
            return data

        def flush(self) -> None:
            pass

        def reset_input_buffer(self) -> None:
            self.reply.clear()

        def close(self) -> None:
            pass

    requests = {
        "get_sync": bl.encode_get_sync(),
        "get_device": bl.encode_get_device(bl.INFO_BL_REV),
        "chip_erase": bl.encode_chip_erase(),
        "full_erase": bl.encode_chip_erase(full=True),
        "chip_verify": bl.encode_chip_verify(),
        "prog_multi": bl.encode_prog_multi(b"\x00\x00\x00\x00"),
        "extf_prog_multi": bl.encode_extf_prog_multi(b"\x00\x00\x00\x00"),
        "extf_erase": bl.encode_extf_erase(4),
        "read_multi": bl.encode_read_multi(4),
        "get_crc": bl.encode_get_crc(),
        "extf_get_crc": bl.encode_extf_get_crc(4),
        "reboot": bl.encode_reboot(),
    }
    client = bl.BootloaderClient(FailedStatusTransport())

    with pytest.raises(fw.BootloaderProtocolError, match="OPERATION FAILED"):
        client._command(requests[operation], reply_size)


def test_partial_transport_write_is_rejected() -> None:
    class PartialWriteTransport:
        """Accept only part of each request."""

        def write(self, data: bytes) -> int:
            return len(data) - 1

        def flush(self) -> None:
            pass

    client = bl.BootloaderClient(PartialWriteTransport())

    with pytest.raises(fw.BootloaderProtocolError, match="wrote 1 of 2 bytes"):
        client._write(bl.encode_get_sync())


def test_client_requires_confirmation_and_reboots_before_closing() -> None:
    transport = FakeBootloaderTransport()

    with pytest.raises(fw.FirmwareConfirmationError, match="explicit confirmation"):
        bl.BootloaderClient(transport).upload(fw.parse_apj(apj(b"abcd")))

    assert transport.rebooted
    assert transport.closed


def test_declined_confirmation_reboots_before_closing() -> None:
    transport = FakeBootloaderTransport()

    with pytest.raises(fw.FirmwareUploadCancelledError, match="not confirmed"):
        bl.BootloaderClient(transport).upload(fw.parse_apj(apj(b"abcd")), confirmation_requested=lambda *_args: False)

    assert transport.rebooted
    assert transport.closed


def test_parse_apj_is_pure_and_requires_declared_size_to_match() -> None:
    contents = apj(b"four", image_size=1)

    with pytest.raises(fw.FirmwareFileError, match="image_size"):
        fw.parse_apj(contents, path=Path("firmware.apj"))


def test_parse_apj_wraps_invalid_unicode_text_as_a_file_error() -> None:
    """The public text parser must not leak UnicodeEncodeError."""
    with pytest.raises(fw.FirmwareFileError, match="cannot parse APJ descriptor"):
        fw.parse_apj("\ud800")


def test_parse_apj_wraps_excessively_nested_json_as_a_file_error() -> None:
    """Deep but size-bounded APJ JSON must not leak RecursionError."""
    contents = b'{"x":' * 50_000 + b"0" + b"}" * 50_000
    assert len(contents) < bl.MAX_APJ_DESCRIPTOR_SIZE

    with pytest.raises(fw.FirmwareFileError):
        fw.parse_apj(contents)


def test_invalid_board_revision_is_a_typed_file_error() -> None:
    with pytest.raises(fw.FirmwareFileError, match="metadata"):
        fw.parse_apj(apj(b"four", board_revision="not-a-number"))


def test_parse_apj_wraps_json_integer_digit_limit_as_file_error() -> None:
    """A JSON number beyond CPython's digit limit must not escape untyped."""
    digit_limit = sys.get_int_max_str_digits()
    if digit_limit == 0:
        pytest.skip("CPython integer digit limit is disabled")

    contents = b'{"board_id":' + (b"9" * (digit_limit + 1)) + b"}"

    with pytest.raises(fw.FirmwareFileError, match="cannot parse APJ descriptor"):
        fw.parse_apj(contents)


def test_padded_payload_capacity_and_compatible_board_mapping_are_checked() -> None:
    image = fw.parse_apj(apj(b"abc"))
    with pytest.raises(fw.FirmwareCompatibilityError, match="exceeds flash"):
        fw.check_compatibility(image, fw.BootloaderInfo(5, 9, 0, 0))

    fw.check_compatibility(image, fw.BootloaderInfo(5, 33, 0, 4))


def test_bounded_decompression_rejects_before_full_output_is_allocated(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fw, "MAX_IMAGE_SIZE", 32)

    limits: list[int] = []

    class BoundedDecompressor:
        """Expose the decompressor output limit supplied by the parser."""

        unconsumed_tail = b"still compressed"
        unused_data = b""
        eof = True

        def decompress(self, _compressed: bytes, max_length: int) -> bytes:
            limits.append(max_length)
            return b"x" * max_length

        def flush(self) -> bytes:
            return b""

    monkeypatch.setattr(fw.zlib, "decompressobj", BoundedDecompressor)

    with pytest.raises(fw.FirmwareFileError, match="exceeds"):
        fw.parse_apj(apj(b"x" * 64))
    assert limits == [33]


def test_parser_rejects_trailing_compressed_data_and_non_text_version() -> None:
    encoded = base64.b64encode(zlib.compress(b"abcd") + b"unexpected").decode()
    trailing_data = json.dumps({"board_id": 9, "image_size": 4, "image": encoded})

    with pytest.raises(fw.FirmwareFileError, match="trailing bytes"):
        fw.parse_apj(trailing_data)
    with pytest.raises(fw.FirmwareFileError, match="version metadata"):
        fw.parse_apj(apj(b"abcd", version=46))
    with pytest.raises(fw.FirmwareFileError, match="git_identity metadata"):
        fw.parse_apj(apj(b"abcd", git_identity=42))


def test_parser_rejects_oversized_encoded_blob_before_base64_decode(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(fw, "MAX_ENCODED_BLOB_SIZE", 8)

    with pytest.raises(fw.FirmwareFileError, match="encoded"):
        fw.parse_apj(apj(b"abcd"))


def test_reader_rejects_oversized_apj_descriptor_before_reading(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    path = tmp_path / "firmware.apj"
    path.write_bytes(apj(b"abcd"))
    monkeypatch.setattr(bl, "MAX_APJ_DESCRIPTOR_SIZE", 8)

    with pytest.raises(fw.FirmwareFileError, match="descriptor exceeds"):
        bl.load_apj(path)


def test_load_apj_rejects_non_apj_suffix(tmp_path: Path) -> None:
    path = tmp_path / "firmware.bin"
    path.write_bytes(b"whatever")

    with pytest.raises(fw.FirmwareFileError, match="unsupported firmware format"):
        bl.load_apj(path)


def test_encode_extf_erase_rejects_out_of_range_size() -> None:
    with pytest.raises(ValueError, match="external flash size"):
        bl.encode_extf_erase(0)
    with pytest.raises(ValueError, match="external flash size"):
        bl.encode_extf_erase(0x1_0000_0000)


def test_bootloader_client_rejects_non_positive_timeout() -> None:
    with pytest.raises(ValueError, match="timeout must be positive"):
        bl.BootloaderClient(FakeBootloaderTransport(), timeout=0)


def test_identify_rejects_unsupported_protocol_revision() -> None:
    transport = FakeBootloaderTransport(revision=1)
    with pytest.raises(fw.BootloaderProtocolError, match="unsupported bootloader protocol revision"):
        bl.BootloaderClient(transport).identify()


def test_bootloader_port_is_re_resolved_by_usb_identity_and_ambiguity_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A re-enumerated bootloader must not reuse an arbitrary stale serial port."""
    reenumerated = ListPortInfo("COM11")
    reenumerated.location = "1-2.3"
    reenumerated.serial_number = "FC-123"
    monkeypatch.setattr(bl.serial.tools.list_ports, "comports", lambda: [reenumerated])

    identity = bl.SerialDeviceIdentity(location="1-2.3", serial_number="FC-123")
    assert bl.resolve_bootloader_device("COM7", identity) == "COM11"

    duplicate = ListPortInfo("COM12")
    duplicate.location = "1-2.3"
    duplicate.serial_number = "FC-123"
    monkeypatch.setattr(bl.serial.tools.list_ports, "comports", lambda: [reenumerated, duplicate])
    with pytest.raises(OSError, match="cannot uniquely"):
        bl.resolve_bootloader_device("COM7", identity)


def test_usb_identity_is_used_for_reenumerated_linux_devices(monkeypatch: pytest.MonkeyPatch) -> None:
    """A matching USB identity must win over the old Linux device path."""
    reenumerated = ListPortInfo("/dev/ttyACM1")
    reenumerated.location = "1-2.3"
    reenumerated.serial_number = "FC-123"
    monkeypatch.setattr(bl.serial.tools.list_ports, "comports", lambda: [reenumerated])

    identity = bl.SerialDeviceIdentity(location="1-2.3", serial_number="FC-123")

    assert bl.resolve_bootloader_device("/dev/ttyACM0", identity) == "/dev/ttyACM1"


def test_bootloader_port_prefers_usb_identity_over_reused_linux_device_path(monkeypatch: pytest.MonkeyPatch) -> None:
    """A newly assigned tty path must not override the captured controller identity."""
    reenumerated = ListPortInfo("/dev/ttyACM1")
    reenumerated.location = "1-2.3"
    reenumerated.serial_number = "FC-123"
    monkeypatch.setattr(bl.serial.tools.list_ports, "comports", lambda: [reenumerated])

    assert (
        bl.resolve_bootloader_device("/dev/ttyACM0", bl.SerialDeviceIdentity(location="1-2.3", serial_number="FC-123"))
        == "/dev/ttyACM1"
    )


def test_bootloader_upload_requires_usb_metadata(monkeypatch: pytest.MonkeyPatch) -> None:
    """The upload gate rejects a connection with no stable USB metadata."""
    monkeypatch.setattr(bl.serial.tools.list_ports, "comports", list)

    identity = bl.capture_serial_device_identity("/dev/ttyACM0")

    assert identity is None
    assert not bl.has_stable_bootloader_device_identity("/dev/ttyACM0", identity)


def test_bootloader_port_refuses_a_different_usb_serial(monkeypatch: pytest.MonkeyPatch) -> None:
    """A different USB serial number cannot satisfy the captured identity."""
    replacement = ListPortInfo("/dev/ttyACM1")
    replacement.location = "1-2.3"
    replacement.serial_number = "OTHER"
    monkeypatch.setattr(bl.serial.tools.list_ports, "comports", lambda: [replacement])
    identity = bl.SerialDeviceIdentity(
        location="1-2.3",
        serial_number="ORIGINAL",
    )

    with pytest.raises(OSError, match="cannot uniquely"):
        bl.resolve_bootloader_device("/dev/ttyACM0", identity)


def test_client_reports_recovery_error_when_pre_erase_reboot_fails() -> None:
    class RebootFailureTransport(FakeBootloaderTransport):
        """Fail reboot writes to exercise the recovery error path."""

        def write(self, data: bytes) -> int:
            if data[:1] == bl.REBOOT:
                msg = "reboot write failed"
                raise OSError(msg)
            return super().write(data)

    transport = RebootFailureTransport(board_id=9)
    image = fw.parse_apj(apj(b"abcd", board_id=42))

    with pytest.raises(fw.FirmwareBootloaderRecoveryError, match="power-cycle"):
        bl.BootloaderClient(transport).upload(image, confirmation_requested=lambda *_args: True)

    assert transport.closed


def test_abort_before_erase_requires_a_successful_reboot_ack() -> None:
    class FailedRebootTransport(FakeBootloaderTransport):
        """Reject the best-effort reboot command instead of merely accepting its write."""

        def write(self, data: bytes) -> int:
            if data[:1] == bl.REBOOT:
                self._reply.extend(bl.INSYNC + bl.FAILED)
                return len(data)
            return super().write(data)

    assert not bl.BootloaderClient(FailedRebootTransport()).abort_before_erase()


def test_client_accepts_no_ack_reboot_when_pre_erase_abort_uses_protocol_v2() -> None:
    class V2NoAckRebootTransport(FakeBootloaderTransport):
        """Protocol revision two reboots immediately and does not acknowledge it."""

        def write(self, data: bytes) -> int:
            if data[:1] == bl.REBOOT:
                self.rebooted = True
                self.commands.append(bl.REBOOT)
                self.requests.append(data)
                return len(data)
            return super().write(data)

    transport = V2NoAckRebootTransport(revision=2)

    with pytest.raises(fw.FirmwareUploadCancelledError, match="not confirmed"):
        bl.BootloaderClient(transport).upload(fw.parse_apj(apj(b"abcd")), confirmation_requested=lambda *_args: False)

    assert transport.rebooted
    assert transport.closed


def test_close_failure_does_not_mask_upload_failure() -> None:
    class CloseFailureTransport(FakeBootloaderTransport):
        """Raise while closing so cleanup cannot hide the protocol failure."""

        def close(self) -> None:
            msg = "close failed"
            raise RuntimeError(msg)

        def write(self, data: bytes) -> int:
            if data[:1] == bl.PROG_MULTI:
                msg = "programming write failed"
                raise OSError(msg)
            return super().write(data)

    with pytest.raises(fw.BootloaderProtocolError, match="programming write failed"):
        bl.BootloaderClient(CloseFailureTransport()).upload(
            fw.parse_apj(apj(b"abcd")), confirmation_requested=lambda *_args: True
        )


def test_full_erase_is_refused_before_any_flash_command() -> None:
    """The client refuses full erase until it can determine the board capability safely."""
    transport = FakeBootloaderTransport()

    with pytest.raises(fw.FirmwareCompatibilityError, match="full firmware erase"):
        bl.BootloaderClient(transport).upload(
            fw.parse_apj(apj(b"abcd")), full_erase=True, confirmation_requested=lambda *_args: True
        )

    assert bl.CHIP_FULL_ERASE not in transport.commands
    assert transport.flash == b""


def test_backend_refuses_full_erase_before_rebooting_into_the_bootloader() -> None:
    """
    Full erase is rejected before the board is rebooted into the bootloader.

    GIVEN: A caller requests full_erase, which cannot be supported safely yet
    WHEN: The upload runs through the backend
    THEN: It refuses before _enter_bootloader fires, so the flight controller is
        never rebooted and its MAVLink link is never dropped for nothing
    """
    entered = False

    def enter() -> None:
        nonlocal entered
        entered = True

    def factory(*_args: object) -> bl.BootloaderTransport:
        msg = "serial transport must not be opened when full erase is refused"
        raise AssertionError(msg)

    backend = bl.FlightControllerBootloaderBackend("COM7", 115200, enter_bootloader=enter, serial_factory=factory)

    with pytest.raises(fw.FirmwareCompatibilityError, match="full firmware erase"):
        backend.upload(fw.parse_apj(apj(b"abcd")), full_erase=True, confirmation_requested=lambda *_args: True)

    assert not entered


def test_backend_rejects_invalid_timeout_before_entering_bootloader() -> None:
    entered = False

    def enter() -> None:
        nonlocal entered
        entered = True

    with pytest.raises(ValueError, match="timeout"):
        bl.FlightControllerBootloaderBackend("COM7", 115200, timeout=0, enter_bootloader=enter)

    assert not entered


class _Master:
    def __init__(self) -> None:
        self.held_in_bootloader = False

    def reboot_autopilot(self, *, hold_in_bootloader: bool) -> None:
        self.held_in_bootloader = hold_in_bootloader


class _Connection:
    def __init__(self, device: str = "COM7") -> None:
        self.master = _Master()
        self.bootloader_only = False
        self.bootloader_device_identity: bl.SerialDeviceIdentity | None = None
        self.comport = object()
        self.comport_device = device
        self.baudrate = 115200
        self.active_baudrate = 921600
        self.info = FlightControllerInfo()
        self.info.apj_board_id = "9"
        self.disconnected = False
        self.reconnected = False
        self.reconnect_baudrate: int | None = None
        self.reconnect_device: str | None = None

    def discover_connections(self, **_kwargs: object) -> None:
        pass

    def disconnect(self) -> None:
        self.disconnected = True
        self.master = None  # type: ignore[assignment]

    def create_connection_with_retry(self, *_args: object, **kwargs: object) -> str:
        self.reconnected = True
        self.reconnect_baudrate = kwargs.get("baudrate") if isinstance(kwargs.get("baudrate"), int) else None
        return ""

    def connect(self, device: str, **kwargs: object) -> str:
        self.reconnect_device = device
        self.comport_device = device
        self.master = _Master()
        return self.create_connection_with_retry(**kwargs)


class _Params:
    def __init__(self) -> None:
        self.cleared = 0
        self.fc_parameters: dict[str, float] = {}

    def clear_parameters(self) -> None:
        self.cleared += 1
        self.fc_parameters.clear()


class _Commands:
    COMMAND_ACK_TIMEOUT = 5.0

    def __init__(self, result: tuple[bool, str] = (True, "")) -> None:
        self.result = result
        self.calls: list[dict[str, object]] = []

    def send_command_and_wait_ack(self, **kwargs: object) -> tuple[bool, str]:
        self.calls.append(kwargs)
        return self.result

    def reboot_to_bootloader(self) -> tuple[bool, str]:
        return self.send_command_and_wait_ack(param1=3)


def test_facade_reconnects_using_the_reenumerated_serial_device(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """
    Reconnection follows the controller's stable identity after re-enumeration.

    GIVEN: The controller was connected on COM7 and is captured with a stable USB identity
    WHEN: Flashing makes the controller reappear on COM13
    THEN: The facade reconnects through COM13 and updates the active connection
    """
    connection = _Connection()
    params = _Params()
    commands = _Commands()
    transport = FakeBootloaderTransport()
    controller = FlightController(
        connection_manager=connection,  # type: ignore[arg-type]
        params_manager=params,  # type: ignore[arg-type]
        commands_manager=commands,  # type: ignore[arg-type]
        files_manager=object(),  # type: ignore[arg-type]
    )
    path = tmp_path / "firmware.apj"
    path.write_bytes(apj(b"abcd"))
    monkeypatch.setattr(
        "ardupilot_methodic_configurator.backend_flightcontroller.resolve_bootloader_device",
        lambda _device, _identity: "COM13",
    )

    controller.upload_apj_firmware(
        path,
        expected_firmware_sha256=trusted_digest(b"abcd"),
        serial_factory=lambda *_args: transport,
        confirmation_requested=lambda *_args: True,
    )

    assert connection.disconnected
    assert connection.reconnected
    assert connection.reconnect_device == "COM13"
    assert connection.reconnect_baudrate == 921600
    assert commands.calls[0]["param1"] == 3
    assert transport.closed
    assert params.cleared == 2


def test_facade_routes_bootloader_and_entry_delays_to_injected_sleep(tmp_path: Path) -> None:
    sleeps: list[float] = []

    class EmptyOnceTransport(FakeBootloaderTransport):
        """Return one empty read before providing the bootloader response."""

        empty_reads = 1

        def read(self, size: int = 1) -> bytes:
            if self.empty_reads:
                self.empty_reads -= 1
                return b""
            return super().read(size)

    connection = _Connection()
    controller = FlightController(
        connection_manager=connection,  # type: ignore[arg-type]
        params_manager=_Params(),  # type: ignore[arg-type]
        commands_manager=_Commands(),  # type: ignore[arg-type]
        files_manager=object(),  # type: ignore[arg-type]
        sleep=sleeps.append,
    )
    path = tmp_path / "firmware.apj"
    path.write_bytes(apj(b"abcd"))

    controller.upload_apj_firmware(
        path,
        expected_firmware_sha256=trusted_digest(b"abcd"),
        serial_factory=lambda *_args: EmptyOnceTransport(),
        confirmation_requested=lambda *_args: True,
    )

    assert sleeps == [0.3, 0.01]


def test_facade_verifies_board_identity_after_reconnect(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """
    A successful serial reconnect still requires the expected APJ board identity.

    GIVEN: The bootloader flashes successfully but the reconnected MAVLink board is different
    WHEN: The facade completes the reconnect step
    THEN: It rejects the result with a firmware identity error
    """

    class WrongBoardAfterReconnect(_Connection):
        """Change the reported board identity when the new MAVLink connection opens."""

        def create_connection_with_retry(self, *_args: object, **kwargs: object) -> str:
            result = super().create_connection_with_retry(*_args, **kwargs)
            self.info.apj_board_id = "42"
            return result

    connection = WrongBoardAfterReconnect()
    controller = FlightController(
        connection_manager=connection,  # type: ignore[arg-type]
        params_manager=_Params(),  # type: ignore[arg-type]
        commands_manager=_Commands(),  # type: ignore[arg-type]
        files_manager=object(),  # type: ignore[arg-type]
    )
    path = tmp_path / "firmware.apj"
    path.write_bytes(apj(b"abcd"))
    monkeypatch.setattr(
        "ardupilot_methodic_configurator.backend_flightcontroller.resolve_bootloader_device",
        lambda _device, _identity: "COM13",
    )

    with pytest.raises(fw.FirmwareIdentityError, match="does not match firmware"):
        controller.upload_apj_firmware(
            path,
            expected_firmware_sha256=trusted_digest(b"abcd"),
            serial_factory=lambda *_args: FakeBootloaderTransport(),
            confirmation_requested=lambda *_args: True,
        )

    assert connection.reconnected
    assert connection.reconnect_device == "COM13"


def test_facade_waits_for_serial_identity_to_reappear_before_reconnecting(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    Reconnection waits while the board is temporarily absent during re-enumeration.

    GIVEN: The stable USB identity is unavailable during the first resolver calls
    WHEN: The firmware upload completes and starts reconnection
    THEN: The facade retries identity resolution and connects after the board reappears
    """
    connection = _Connection()
    commands = _Commands()
    controller = FlightController(
        connection_manager=connection,  # type: ignore[arg-type]
        params_manager=_Params(),  # type: ignore[arg-type]
        commands_manager=commands,  # type: ignore[arg-type]
        files_manager=object(),  # type: ignore[arg-type]
    )
    path = tmp_path / "firmware.apj"
    path.write_bytes(apj(b"abcd"))
    resolver_calls = 0

    def resolve(_device: str, _identity: object) -> str:
        nonlocal resolver_calls
        resolver_calls += 1
        if resolver_calls < 3:
            msg = "device is still re-enumerating"
            raise OSError(msg)
        return "COM13"

    monkeypatch.setattr(
        "ardupilot_methodic_configurator.backend_flightcontroller.resolve_bootloader_device",
        resolve,
    )

    controller.upload_apj_firmware(
        path,
        expected_firmware_sha256=trusted_digest(b"abcd"),
        serial_factory=lambda *_args: FakeBootloaderTransport(),
        confirmation_requested=lambda *_args: True,
    )

    assert resolver_calls == 3
    assert connection.reconnect_device == "COM13"


def test_facade_retries_reconnect_when_connect_returns_an_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """
    Reconnection keeps trying while connect() reports a transient failure.

    GIVEN: resolve_bootloader_device succeeds at once but the board is not open yet
    WHEN: connect() returns an error string on the first attempts then an empty string
    THEN: The facade spends the retry budget and reports success once connect() succeeds
    """
    connect_results = iter(["port not ready", "port not ready", ""])

    class _FlakyConnection(_Connection):
        def connect(self, device: str, **kwargs: object) -> str:
            self.reconnect_device = device
            self.comport_device = device
            self.master = _Master()
            error = next(connect_results)
            if not error:
                self.reconnected = True
            return error

    connection = _FlakyConnection()
    controller = FlightController(
        connection_manager=connection,  # type: ignore[arg-type]
        params_manager=_Params(),  # type: ignore[arg-type]
        commands_manager=_Commands(),  # type: ignore[arg-type]
        files_manager=object(),  # type: ignore[arg-type]
    )
    path = tmp_path / "firmware.apj"
    path.write_bytes(apj(b"abcd"))
    monkeypatch.setattr(
        "ardupilot_methodic_configurator.backend_flightcontroller.resolve_bootloader_device",
        lambda _device, _identity: "COM13",
    )

    controller.upload_apj_firmware(
        path,
        expected_firmware_sha256=trusted_digest(b"abcd"),
        serial_factory=lambda *_args: FakeBootloaderTransport(),
        confirmation_requested=lambda *_args: True,
    )

    assert connection.reconnected
    assert connection.reconnect_device == "COM13"


def test_facade_reports_reconnect_retry_exhaustion_after_a_verified_flash(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    Reconnect failures consume the bounded retry window and preserve the recovery message.

    GIVEN: The bootloader flash succeeds but every MAVLink reconnect attempt fails
    WHEN: The facade exhausts its reconnect deadline
    THEN: It reports that the verified controller must be reconnected manually
    """
    now = 0.0
    connect_calls = 0

    def clock() -> float:
        return now

    def sleep(delay: float) -> None:
        nonlocal now
        now += delay

    class NeverReadyConnection(_Connection):
        """Keep reporting a transient connection error until the retry deadline."""

        def connect(self, device: str, **kwargs: object) -> str:
            nonlocal connect_calls
            connect_calls += 1
            self.reconnect_device = device
            self.comport_device = device
            self.master = _Master()
            return "port not ready"

    monkeypatch.setattr("ardupilot_methodic_configurator.backend_flightcontroller.FIRMWARE_RECONNECT_RESOLVE_TIMEOUT", 0.25)
    monkeypatch.setattr(
        "ardupilot_methodic_configurator.backend_flightcontroller.resolve_bootloader_device",
        lambda _device, _identity: "COM13",
    )
    connection = NeverReadyConnection()
    controller = FlightController(
        connection_manager=connection,  # type: ignore[arg-type]
        params_manager=_Params(),  # type: ignore[arg-type]
        commands_manager=_Commands(),  # type: ignore[arg-type]
        files_manager=object(),  # type: ignore[arg-type]
        sleep=sleep,
        clock=clock,
    )
    path = tmp_path / "firmware.apj"
    path.write_bytes(apj(b"abcd"))

    with pytest.raises(fw.FirmwareReconnectError, match=r"written and verified.*Reconnect it manually"):
        controller.upload_apj_firmware(
            path,
            expected_firmware_sha256=trusted_digest(b"abcd"),
            serial_factory=lambda *_args: FakeBootloaderTransport(),
            confirmation_requested=lambda *_args: True,
        )

    assert connect_calls == 3
    assert now == pytest.approx(0.6)


def test_facade_reports_rejected_bootloader_entry_without_releasing_serial(tmp_path: Path) -> None:
    """
    A rejected bootloader command stops the upload before disconnecting MAVLink.

    GIVEN: The connected vehicle rejects the reboot-and-hold command
    WHEN: A firmware upload requests bootloader entry
    THEN: The user receives the rejection reason and the active connection remains available
    """
    connection = _Connection()
    commands = _Commands((False, "Command denied"))
    controller = FlightController(
        connection_manager=connection,  # type: ignore[arg-type]
        params_manager=_Params(),  # type: ignore[arg-type]
        commands_manager=commands,  # type: ignore[arg-type]
        files_manager=object(),  # type: ignore[arg-type]
    )
    path = tmp_path / "firmware.apj"
    path.write_bytes(apj(b"abcd"))

    with pytest.raises(fw.FirmwareConnectionError, match="Command denied"):
        controller.upload_apj_firmware(
            path,
            expected_firmware_sha256=trusted_digest(b"abcd"),
            confirmation_requested=lambda *_args: True,
        )

    assert not connection.disconnected
    assert connection.master is not None


@pytest.mark.parametrize("bootloader_board_id", [9, 1234], ids=["matching-board", "wrong-board"])
def test_facade_verifies_bootloader_after_reboot_ack_serial_disconnect(bootloader_board_id: int, tmp_path: Path) -> None:
    """
    An uncertain reboot acknowledgment cannot bypass bootloader and confirmation checks.

    GIVEN: The reboot command is sent, but the serial connection disappears before its ACK.
    WHEN: The facade identifies a matching or mismatched bootloader.
    THEN: A matching board reaches confirmation, while a mismatched board is rejected;
        neither path erases firmware when the user declines confirmation.
    """
    connection = _Connection()
    master = MagicMock()
    master.recv_match.side_effect = serial.SerialException("ClearCommError failed")
    connection.master = master
    params = _Params()
    commands = FlightControllerCommands(params_manager=params, connection_manager=connection)  # type: ignore[arg-type]
    transport = FakeBootloaderTransport(board_id=bootloader_board_id)
    confirm = MagicMock(return_value=False)
    controller = FlightController(
        connection_manager=connection,  # type: ignore[arg-type]
        params_manager=params,  # type: ignore[arg-type]
        commands_manager=commands,
        files_manager=object(),  # type: ignore[arg-type]
        sleep=lambda _delay: None,
    )
    path = tmp_path / "firmware.apj"
    path.write_bytes(apj(b"abcd"))
    expected_error = fw.FirmwareUploadCancelledError if bootloader_board_id == 9 else fw.FirmwareTargetMismatchError

    with pytest.raises(expected_error):
        controller.upload_apj_firmware(
            path,
            expected_firmware_sha256=trusted_digest(b"abcd"),
            serial_factory=lambda *_args: transport,
            confirmation_requested=confirm,
        )

    master.mav.command_long_send.assert_called_once()
    assert connection.disconnected
    assert bl.GET_SYNC in transport.commands
    assert bl.CHIP_ERASE not in transport.commands
    assert bl.PROG_MULTI not in transport.commands
    assert transport.rebooted
    assert confirm.call_count == int(bootloader_board_id == 9)


class _UsbTransition(NamedTuple):
    """Port names and bootloader USB identity for one board."""

    board_id: int
    application_device: str
    bootloader_device: str
    bootloader_serial: str
    bootloader_usb_id: tuple[int, int]


_USB_TRANSITIONS = (
    pytest.param(_UsbTransition(9, "COM31", "COM30", "PX4-serial", (0x26AC, 0x0011)), id="fmuv2-fmuv3"),
    pytest.param(_UsbTransition(11, "COM31", "COM30", "PX4-serial", (0x26AC, 0x0012)), id="fmuv4"),
    pytest.param(_UsbTransition(13, "COM31", "COM30", "PX4-serial", (0x26AC, 0x0013)), id="fmuv4pro"),
    pytest.param(_UsbTransition(50, "COM11", "COM9", "PX4-serial", (0x26AC, 0x0032)), id="pixhawk4"),
    pytest.param(_UsbTransition(53, "COM31", "COM30", "PX4-serial", (0x3185, 0x0035)), id="pixhawk6x"),
    pytest.param(_UsbTransition(56, "COM31", "COM30", "PX4-serial", (0x3185, 0x0038)), id="pixhawk6c"),
    pytest.param(_UsbTransition(88, "COM31", "COM30", "PX4-serial", (0x26AC, 0x0030)), id="mindpx-v2"),
    pytest.param(_UsbTransition(1063, "COM28", "COM26", "FC-serial", (0x2DAE, 0x1058)), id="cubeorange-plus"),
    pytest.param(_UsbTransition(7000, "COM31", "COM30", "0", (0x3163, 0x004C)), id="cuav-7-nano"),
)


@pytest.mark.parametrize("usb_transition", _USB_TRANSITIONS)
def test_facade_finds_reenumerated_bootloader_and_recovers_after_cancellation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, usb_transition: _UsbTransition
) -> None:
    """
    A bootloader can use a different COM port and may report a different USB serial.

    GIVEN: The controller loses the reboot acknowledgment and its bootloader appears at the same USB location.
    WHEN: The user declines the final flash confirmation.
    THEN: The bootloader is identified, no erase occurs, and strict serial matching reconnects
        the original application port.
    """
    bootloader_port = ListPortInfo(usb_transition.bootloader_device)
    bootloader_port.location = "1-4:x.2"
    bootloader_port.serial_number = usb_transition.bootloader_serial
    bootloader_port.vid, bootloader_port.pid = usb_transition.bootloader_usb_id
    firmware_port = ListPortInfo(usb_transition.application_device)
    firmware_port.location = "1-4:x.0"
    firmware_port.serial_number = "FC-serial"
    ports = [bootloader_port]
    monkeypatch.setattr(bl.serial.tools.list_ports, "comports", lambda: ports)
    monkeypatch.setattr(
        "ardupilot_methodic_configurator.backend_flightcontroller.capture_serial_device_identity",
        lambda _d: bl.SerialDeviceIdentity(location="1-4:x.0", serial_number="FC-serial"),
    )

    class ReenumeratingTransport(FakeBootloaderTransport):
        """The firmware serial identity returns after a successful safe reboot."""

        def write(self, data: bytes) -> int:
            written = super().write(data)
            if data[:1] == bl.REBOOT:
                ports[:] = [firmware_port]
            return written

    connection = _Connection(device=usb_transition.application_device)
    connection.info.apj_board_id = str(usb_transition.board_id)
    connection.master = MagicMock()
    connection.master.recv_match.side_effect = serial.SerialException("ClearCommError failed")
    params = _Params()
    transport = ReenumeratingTransport(board_id=usb_transition.board_id)
    opened_ports: list[str] = []
    confirm = MagicMock(return_value=False)

    def open_transport(device: str, _baudrate: int, _timeout: float) -> bl.BootloaderTransport:
        opened_ports.append(device)
        return transport

    controller = FlightController(
        connection_manager=connection,  # type: ignore[arg-type]
        params_manager=params,  # type: ignore[arg-type]
        commands_manager=FlightControllerCommands(
            params_manager=params,  # type: ignore[arg-type]
            connection_manager=connection,  # type: ignore[arg-type]
        ),
        files_manager=object(),  # type: ignore[arg-type]
        sleep=lambda _delay: None,
    )
    path = tmp_path / "firmware.apj"
    path.write_bytes(apj(b"abcd", board_id=usb_transition.board_id))

    with pytest.raises(fw.FirmwareUploadCancelledError):
        controller.upload_apj_firmware(
            path,
            expected_firmware_sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
            serial_factory=open_transport,
            confirmation_requested=confirm,
        )

    assert opened_ports == [usb_transition.bootloader_device]
    confirm.assert_called_once()
    assert bl.CHIP_ERASE not in transport.commands
    assert bl.PROG_MULTI not in transport.commands
    assert transport.rebooted
    assert connection.reconnect_device == usb_transition.application_device


def test_facade_requires_trusted_sha_before_flashing(tmp_path: Path) -> None:
    connection = _Connection()
    controller = FlightController(
        connection_manager=connection,  # type: ignore[arg-type]
        params_manager=_Params(),  # type: ignore[arg-type]
        commands_manager=_Commands(),  # type: ignore[arg-type]
        files_manager=object(),  # type: ignore[arg-type]
    )
    path = tmp_path / "firmware.apj"
    path.write_bytes(apj(b"abcd"))

    with pytest.raises(fw.FirmwareConfirmationError, match="trusted SHA-256"):
        controller.upload_apj_firmware(
            path,
            expected_firmware_sha256=None,
            serial_factory=lambda *_args: FakeBootloaderTransport(),
            confirmation_requested=lambda *_args: True,
        )
    assert not connection.disconnected


def test_facade_validates_the_trusted_digest_before_bootloader_entry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """The facade must not allow a selected APJ to bypass its release digest."""
    calls: list[str] = []
    connection = _Connection()
    controller = FlightController(
        connection_manager=connection,  # type: ignore[arg-type]
        params_manager=_Params(),  # type: ignore[arg-type]
        commands_manager=_Commands(),  # type: ignore[arg-type]
        files_manager=object(),  # type: ignore[arg-type]
    )
    path = tmp_path / "firmware.apj"
    path.write_bytes(apj(b"abcd"))
    monkeypatch.setattr(
        "ardupilot_methodic_configurator.backend_flightcontroller.verify_expected_firmware_digest",
        lambda _image, digest: calls.append(digest),
    )

    controller.upload_apj_firmware(
        path,
        expected_firmware_sha256="0" * 64,
        serial_factory=lambda *_args: FakeBootloaderTransport(),
        confirmation_requested=lambda *_args: True,
    )

    assert calls == ["0" * 64]


def test_facade_reports_a_verified_flash_when_automatic_reconnect_fails(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A post-flash port ambiguity must tell the user to reconnect manually."""
    connection = _Connection()
    controller = FlightController(
        connection_manager=connection,  # type: ignore[arg-type]
        params_manager=_Params(),  # type: ignore[arg-type]
        commands_manager=_Commands(),  # type: ignore[arg-type]
        files_manager=object(),  # type: ignore[arg-type]
    )
    path = tmp_path / "firmware.apj"
    path.write_bytes(apj(b"abcd"))
    monkeypatch.setattr("ardupilot_methodic_configurator.backend_flightcontroller.FIRMWARE_RECONNECT_RESOLVE_TIMEOUT", 0)

    with pytest.raises(fw.FirmwareReconnectError, match=r"written and verified.*Reconnect it manually"):
        controller.upload_apj_firmware(
            path,
            expected_firmware_sha256=trusted_digest(b"abcd"),
            serial_factory=lambda *_args: FakeBootloaderTransport(),
            confirmation_requested=lambda *_args: True,
        )


def test_facade_refuses_network_mavlink_connection() -> None:
    connection = _Connection("udp:127.0.0.1:14550")
    controller = FlightController(
        connection_manager=connection,  # type: ignore[arg-type]
        params_manager=_Params(),  # type: ignore[arg-type]
        commands_manager=object(),  # type: ignore[arg-type]
        files_manager=object(),  # type: ignore[arg-type]
    )

    with pytest.raises(fw.FirmwareConnectionError, match="direct serial"):
        controller.upload_apj_firmware(Path("ignored.apj"))


def test_facade_requires_pre_reboot_board_identity(tmp_path: Path) -> None:
    connection = _Connection()
    connection.info.apj_board_id = ""
    controller = FlightController(
        connection_manager=connection,  # type: ignore[arg-type]
        params_manager=_Params(),  # type: ignore[arg-type]
        commands_manager=object(),  # type: ignore[arg-type]
        files_manager=object(),  # type: ignore[arg-type]
    )
    path = tmp_path / "firmware.apj"
    path.write_bytes(apj(b"abcd"))

    with pytest.raises(fw.FirmwareConnectionError, match="APJ board_id"):
        controller.upload_apj_firmware(
            path,
            expected_firmware_sha256=trusted_digest(b"abcd"),
            confirmation_requested=lambda *_args: True,
        )

    assert not connection.master.held_in_bootloader


def test_facade_requires_stable_usb_identity_before_bootloader_entry(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An unidentifiable serial connection must not be rebooted into the bootloader."""
    connection = _Connection()
    controller = FlightController(
        connection_manager=connection,  # type: ignore[arg-type]
        params_manager=_Params(),  # type: ignore[arg-type]
        commands_manager=_Commands(),  # type: ignore[arg-type]
        files_manager=object(),  # type: ignore[arg-type]
    )
    path = tmp_path / "firmware.apj"
    path.write_bytes(apj(b"abcd"))
    monkeypatch.setattr(
        "ardupilot_methodic_configurator.backend_flightcontroller.has_stable_bootloader_device_identity",
        bl.has_stable_bootloader_device_identity,
    )

    with pytest.raises(fw.FirmwareConnectionError, match="stable USB"):
        controller.upload_apj_firmware(
            path,
            expected_firmware_sha256=trusted_digest(b"abcd"),
            confirmation_requested=lambda *_args: True,
        )

    assert not connection.master.held_in_bootloader


def test_backend_retries_serial_open_after_bootloader_entry(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level("DEBUG")
    image = fw.parse_apj(apj(b"abcd"))
    attempts = 0
    delays: list[float] = []
    entered = False
    transport = FakeBootloaderTransport()

    def enter() -> None:
        nonlocal entered
        entered = True

    def open_transport(*_args: object) -> bl.BootloaderTransport:
        nonlocal attempts
        attempts += 1
        if attempts == 1:
            msg = "bootloader port has not appeared yet"
            raise OSError(msg)
        return transport

    backend = bl.FlightControllerBootloaderBackend(
        "COM7",
        115200,
        enter_bootloader=enter,
        serial_factory=open_transport,
        open_retries=2,
        retry_delay=0.25,
        sleep=delays.append,
    )

    backend.upload(image, confirmation_requested=lambda *_args: True)

    assert entered
    assert attempts == 2
    assert delays == [0.25]
    assert "Unable to open bootloader serial port for COM7: bootloader port has not appeared yet" in caplog.text
    assert "Opening bootloader serial port COM7 at 115200 baud" in caplog.text


def test_backend_requires_manual_recovery_after_all_serial_open_retries_fail() -> None:
    """
    Exhausting the bootloader port-open budget is reported as a recovery action.

    GIVEN: The controller entered bootloader mode but its serial port never opens
    WHEN: Every configured serial-open attempt fails
    THEN: The backend reports all attempts and asks the user to power-cycle the controller
    """
    attempts = 0
    delays: list[float] = []

    def enter() -> None:
        pass

    def open_transport(*_args: object) -> bl.BootloaderTransport:
        nonlocal attempts
        attempts += 1
        msg = "bootloader port is still absent"
        raise OSError(msg)

    backend = bl.FlightControllerBootloaderBackend(
        "COM7",
        115200,
        enter_bootloader=enter,
        serial_factory=open_transport,
        open_retries=3,
        retry_delay=0.25,
        sleep=delays.append,
    )

    with pytest.raises(fw.FirmwareBootloaderRecoveryError, match="power-cycle") as error:
        backend.upload(fw.parse_apj(apj(b"abcd")), confirmation_requested=lambda *_args: True)

    assert attempts == 3
    assert delays == [0.25, 0.25]
    assert "bootloader port is still absent" in str(error.value)


def test_backend_clamps_final_retry_sleep_to_remaining_budget() -> None:
    delays: list[float] = []
    now = 0.0

    def clock() -> float:
        return now

    def sleep(delay: float) -> None:
        nonlocal now
        delays.append(delay)
        now += delay

    def open_transport(*_args: object) -> bl.BootloaderTransport:
        msg = "bootloader port is still absent"
        raise OSError(msg)

    backend = bl.FlightControllerBootloaderBackend(
        "COM7",
        115200,
        serial_factory=open_transport,
        open_retries=10,
        retry_delay=10.0,
        clock=clock,
        sleep=sleep,
    )

    with pytest.raises(fw.FirmwareBootloaderRecoveryError, match="power-cycle"):
        backend.upload(fw.parse_apj(apj(b"abcd")), confirmation_requested=lambda *_args: True)

    assert delays == [10.0, 5.0]
    assert now == bl.BOOTLOADER_ENUMERATION_TIMEOUT


def test_backend_honours_cancellation_during_bootloader_discovery() -> None:
    attempts = 0

    def enter() -> None:
        pass

    def open_transport(*_args: object) -> bl.BootloaderTransport:
        nonlocal attempts
        attempts += 1
        msg = "bootloader port is still absent"
        raise OSError(msg)

    backend = bl.FlightControllerBootloaderBackend(
        "COM7",
        115200,
        enter_bootloader=enter,
        serial_factory=open_transport,
        open_retries=3,
        retry_delay=0.25,
        sleep=lambda _delay: None,
    )

    checks = iter([False, False, True])
    with pytest.raises(fw.FirmwareBootloaderRecoveryError, match=r"cancelled.*power-cycle"):
        backend.upload(
            fw.parse_apj(apj(b"abcd")),
            cancellation_requested=lambda: next(checks),
            confirmation_requested=lambda *_args: True,
        )

    assert attempts == 1


def test_backend_default_open_retry_budget_covers_bootloader_enumeration() -> None:
    backend = bl.FlightControllerBootloaderBackend("COM7", 115200)

    assert backend._open_retries == bl.BOOTLOADER_OPEN_RETRIES  # pylint: disable=protected-access
    assert bl.BOOTLOADER_ENUMERATION_TIMEOUT >= 10.0
    assert backend._open_retries * bl.BOOTLOADER_RETRY_DELAY >= bl.BOOTLOADER_ENUMERATION_TIMEOUT  # pylint: disable=protected-access


def test_backend_bootloader_discovery_uses_a_wall_clock_budget(caplog: pytest.LogCaptureFixture) -> None:
    caplog.set_level("DEBUG")
    now = 0.0
    attempts = 0
    timeouts: list[float] = []

    class EmptyTransport(FakeBootloaderTransport):
        """Never answer identification, as with a serial port in the wrong mode."""

        def read(self, size: int = 1) -> bytes:
            del size
            return b""

    transports: list[EmptyTransport] = []

    def clock() -> float:
        return now

    def sleep(delay: float) -> None:
        nonlocal now
        now += delay

    def open_transport(_device: str, _baudrate: int, timeout: float) -> bl.BootloaderTransport:
        nonlocal attempts
        attempts += 1
        timeouts.append(timeout)
        transport = EmptyTransport()
        transports.append(transport)
        return transport

    backend = bl.FlightControllerBootloaderBackend(
        "COM7",
        115200,
        serial_factory=open_transport,
        open_retries=100,
        timeout=2.0,
        retry_delay=0.7,
        clock=clock,
        sleep=sleep,
    )

    with pytest.raises(fw.FirmwareBootloaderRecoveryError, match=r"could not confirm reboot.*power-cycle") as error:
        backend.upload(fw.parse_apj(apj(b"abcd")), confirmation_requested=lambda *_args: True)

    # The final identification attempt starts with only 1.5 seconds remaining,
    # and the best-effort reboot gets its own bounded recovery budget.
    assert now == pytest.approx(bl.BOOTLOADER_ENUMERATION_TIMEOUT + bl.BOOTLOADER_ABORT_TIMEOUT)
    assert attempts == 6
    assert timeouts[-1] == pytest.approx(1.5)
    assert "Bootloader identification failed: timeout waiting for 2 bootloader bytes; received 0" in str(error.value)
    assert "Bootloader identification attempt 1 failed: timeout waiting for 2 bootloader bytes; received 0" in caplog.text
    assert "Bootloader recovery reboot failed: timeout waiting for 2 bootloader bytes; received 0" in caplog.text
    assert all(bl.CHIP_ERASE not in transport.commands and bl.PROG_MULTI not in transport.commands for transport in transports)


class _FailedProgrammingTransport(FakeBootloaderTransport):
    """Reject the first programming write, after the erase."""

    def write(self, data: bytes) -> int:
        if data[:1] == bl.PROG_MULTI:
            self._reply.extend(bl.INSYNC + bl.FAILED)
            return len(data)
        return super().write(data)


class _UnidentifiableTransport(FakeBootloaderTransport):
    """Fail identification but still acknowledge the reboot request."""

    def write(self, data: bytes) -> int:
        if data[:1] == bl.GET_DEVICE:
            self._reply.extend(bl.INSYNC + bl.FAILED)
            return len(data)
        return super().write(data)


def _refuse_confirmation(*_args: object) -> bool:
    return False


def _fail_confirmation(*_args: object) -> bool:
    msg = "confirmation UI failed"
    raise RuntimeError(msg)


@pytest.mark.parametrize(
    ("transport", "confirmation", "failure", "rebooted"),
    [
        (FakeBootloaderTransport(), _refuse_confirmation, fw.FirmwareUploadCancelledError, True),
        (FakeBootloaderTransport(), _fail_confirmation, RuntimeError, True),
        (_UnidentifiableTransport(), lambda *_args: True, fw.BootloaderProtocolError, True),
        (_FailedProgrammingTransport(), lambda *_args: True, fw.BootloaderProtocolError, False),
    ],
    ids=["declined", "confirmation-callback-error", "identification-failed", "failed-after-erase"],
)
def test_backend_reports_whether_a_failed_upload_rebooted_the_board_out_of_its_bootloader(
    transport: FakeBootloaderTransport,
    confirmation: Callable[..., bool],
    failure: type[Exception],
    rebooted: bool,
) -> None:
    """
    The backend, not the exception, says whether the board left its bootloader without erasing.

    GIVEN: An upload that fails at different stages
    WHEN: The failure reaches the caller
    THEN: The backend reports a reboot only when the abort happened before the erase
    """
    backend = bl.FlightControllerBootloaderBackend(
        "COM7", 115200, serial_factory=lambda *_args: transport, open_retries=1, sleep=lambda _delay: None
    )
    assert not backend.bootloader_rebooted

    with pytest.raises(failure):
        backend.upload(fw.parse_apj(apj(b"abcd")), confirmation_requested=confirmation)

    assert backend.bootloader_rebooted is rebooted
    assert transport.rebooted is rebooted


def test_backend_does_not_report_a_reboot_after_a_successful_upload() -> None:
    transport = FakeBootloaderTransport()
    backend = bl.FlightControllerBootloaderBackend("COM7", 115200, serial_factory=lambda *_args: transport)

    backend.upload(fw.parse_apj(apj(b"abcd")), confirmation_requested=lambda *_args: True)

    assert not backend.bootloader_rebooted


def test_backend_retries_after_a_silent_port_until_the_bootloader_appears() -> None:
    """A silent serial port must not consume the entire discovery deadline."""
    now = 0.0
    attempts = 0

    class SilentTransport(FakeBootloaderTransport):
        """Accept opens but never answer bootloader identification."""

        def read(self, size: int = 1) -> bytes:
            del size
            return b""

    def clock() -> float:
        return now

    def sleep(delay: float) -> None:
        nonlocal now
        now += delay

    def open_transport(_device: str, _baudrate: int, _timeout: float) -> bl.BootloaderTransport:
        nonlocal attempts
        attempts += 1
        return SilentTransport() if now < 3.0 else FakeBootloaderTransport()

    backend = bl.FlightControllerBootloaderBackend(
        "COM7",
        115200,
        serial_factory=open_transport,
        open_retries=10,
        timeout=2.0,
        retry_delay=0.5,
        clock=clock,
        sleep=sleep,
    )

    info = backend.upload(fw.parse_apj(apj(b"abcd")), confirmation_requested=lambda *_args: True)

    assert info.board_id == 9
    assert attempts == 3
    assert now == pytest.approx(5.0)


def test_backend_keeps_command_timeout_when_final_open_attempt_is_clamped(monkeypatch: pytest.MonkeyPatch) -> None:
    """A short final discovery attempt must not shorten later bootloader commands."""
    now = 0.0
    attempts = 0
    open_timeouts: list[float] = []
    client_timeouts: list[float] = []
    info = bl.BootloaderInfo(5, 9, 0, 2048, 1024)

    def clock() -> float:
        return now

    def sleep(delay: float) -> None:
        nonlocal now
        now += delay

    def open_transport(_device: str, _baudrate: int, timeout: float) -> object:
        nonlocal attempts
        attempts += 1
        open_timeouts.append(timeout)
        if attempts == 1:
            msg = "bootloader port has not appeared yet"
            raise OSError(msg)
        return object()

    class StubBootloaderClient:
        """Record discovery construction without requiring protocol traffic."""

        rebooted_before_erase = False

        def __init__(self, _transport: object, *, timeout: float, **_kwargs: object) -> None:
            client_timeouts.append(timeout)

        def identify(self, *, deadline: float | None = None) -> bl.BootloaderInfo:
            del deadline
            return info

        def upload(self, *_args: object, **_kwargs: object) -> bl.BootloaderInfo:
            return info

    monkeypatch.setattr(bl, "BootloaderClient", StubBootloaderClient)
    backend = bl.FlightControllerBootloaderBackend(
        "COM7",
        115200,
        serial_factory=open_transport,
        open_retries=2,
        timeout=2.0,
        retry_delay=14.0,
        clock=clock,
        sleep=sleep,
    )

    result = backend.upload(fw.parse_apj(apj(b"abcd")), confirmation_requested=lambda *_args: True)

    assert result is info
    assert open_timeouts == [2.0, 1.0]
    assert client_timeouts == [2.0]


def test_backend_requires_manual_recovery_when_the_held_bootloader_never_opens() -> None:
    entered = False

    def enter() -> None:
        nonlocal entered
        entered = True

    def open_transport(*_args: object) -> bl.BootloaderTransport:
        msg = "bootloader port has not appeared"
        raise OSError(msg)

    backend = bl.FlightControllerBootloaderBackend(
        "COM7",
        115200,
        enter_bootloader=enter,
        serial_factory=open_transport,
        open_retries=1,
    )

    with pytest.raises(fw.FirmwareBootloaderRecoveryError, match="power-cycle"):
        backend.upload(fw.parse_apj(apj(b"abcd")), confirmation_requested=lambda *_args: True)

    assert entered


def test_backend_retries_bootloader_identification_after_stale_serial_data() -> None:
    """
    A failed identification retry reuses the held bootloader without re-entry.

    GIVEN: The first bootloader connection returns stale synchronization data
    WHEN: The backend closes that connection and retries identification
    THEN: It opens the next transport without requesting bootloader entry again
    """

    class StaleTransport(FakeBootloaderTransport):
        """Replies with stale bytes to the initial synchronization request."""

        def write(self, data: bytes) -> int:
            if data[:1] == bl.GET_SYNC:
                self._reply.extend(b"\x00\x10")
                return len(data)
            return super().write(data)

    stale = StaleTransport()
    working = FakeBootloaderTransport()
    transports = iter([stale, working])
    entries = 0

    def enter() -> None:
        nonlocal entries
        entries += 1

    backend = bl.FlightControllerBootloaderBackend(
        "COM7",
        115200,
        enter_bootloader=enter,
        serial_factory=lambda *_args: next(transports),
        open_retries=2,
        retry_delay=0,
        sleep=lambda _delay: None,
    )

    backend.upload(fw.parse_apj(apj(b"abcd")), confirmation_requested=lambda *_args: True)

    assert stale.closed
    assert working.closed
    assert entries == 1
    assert not stale.rebooted


def test_backend_restores_command_timeout_after_discovery() -> None:
    class TimeoutAwareTransport(FakeBootloaderTransport):
        """Expose pyserial-like timeout attributes for the restoration check."""

        def __init__(self) -> None:
            super().__init__()
            self.timeout = 0.1
            self.write_timeout = 0.1

    transport = TimeoutAwareTransport()

    backend = bl.FlightControllerBootloaderBackend(
        "COM7",
        115200,
        timeout=3.0,
        serial_factory=lambda *_args: transport,
        open_retries=1,
    )

    backend.upload(fw.parse_apj(apj(b"abcd")), confirmation_requested=lambda *_args: True)

    assert transport.timeout == 3.0
    assert transport.write_timeout == 3.0


def test_upload_reports_protocol_stages_and_confirmation_boundary() -> None:
    events: list[tuple[bl.UploadStage, int, int]] = []
    confirmed: list[fw.BootloaderInfo] = []
    transport = FakeBootloaderTransport()

    bl.BootloaderClient(transport).upload(
        fw.parse_apj(apj(b"abcd")),
        confirmation_requested=lambda _image, info: confirmed.append(info) is None,
        progress_callback=lambda stage, done, total: events.append((stage, done, total)),
    )

    assert confirmed == [fw.BootloaderInfo(5, 9, 0, 2048, 1024)]
    assert events == [
        (fw.UploadStage.IDENTIFYING, 0, 1),
        (fw.UploadStage.IDENTIFYING, 1, 1),
        (fw.UploadStage.AWAITING_CONFIRMATION, 0, 1),
        (fw.UploadStage.AWAITING_CONFIRMATION, 1, 1),
        (fw.UploadStage.ERASING, 0, 0),
        (fw.UploadStage.ERASING, 1, 1),
        (fw.UploadStage.PROGRAMMING, 0, 1),
        (fw.UploadStage.PROGRAMMING, 1, 1),
        (fw.UploadStage.VERIFYING, 0, 0),
        (fw.UploadStage.VERIFYING, 1, 1),
        (fw.UploadStage.REBOOTING, 0, 1),
        (fw.UploadStage.REBOOTING, 1, 1),
    ]


def test_verify_failure_reports_the_verifying_stage() -> None:
    class BadCrcTransport(FakeBootloaderTransport):
        """Reports a CRC which cannot match the flashed image."""

        def write(self, data: bytes) -> int:
            if data[:1] == bl.GET_CRC:
                self._reply.extend(struct.pack("<I", 0) + bl.INSYNC + bl.OK)
                return len(data)
            return super().write(data)

    transport = BadCrcTransport()
    with pytest.raises(fw.BootloaderProtocolError, match="CRC") as error:
        bl.BootloaderClient(transport).upload(fw.parse_apj(apj(b"abcd")), confirmation_requested=lambda *_args: True)

    assert error.value.stage == fw.UploadStage.VERIFYING.value
    assert not transport.rebooted


def test_cancellation_is_honoured_before_entering_the_bootloader() -> None:
    transport = FakeBootloaderTransport()

    with pytest.raises(fw.FirmwareUploadCancelledError, match="before entering"):
        bl.BootloaderClient(transport).upload(
            fw.parse_apj(apj(b"abcd")),
            cancellation_requested=lambda: True,
            confirmation_requested=lambda *_args: True,
        )

    assert transport.flash == b""
    assert transport.extf == b""
    assert transport.closed


def test_facade_requires_explicit_confirmation(tmp_path: Path) -> None:
    controller = FlightController(
        connection_manager=_Connection(),  # type: ignore[arg-type]
        params_manager=_Params(),  # type: ignore[arg-type]
        commands_manager=object(),  # type: ignore[arg-type]
        files_manager=object(),  # type: ignore[arg-type]
    )
    path = tmp_path / "firmware.apj"
    path.write_bytes(apj(b"abcd"))

    with pytest.raises(fw.FirmwareConfirmationError, match="explicit confirmation"):
        controller.upload_apj_firmware(path)


@pytest.mark.parametrize(
    ("link_state", "device", "expected"),
    [
        ((True, False, True), "COM7", (True, True)),
        ((False, True, True), "/dev/ttyACM0", (True, True)),
        ((False, False, True), "COM7", (False, False)),
        ((True, False, True), "UDP:127.0.0.1:14550", (True, False)),
        ((True, False, True), "wss://host", (True, False)),
        ((True, False, False), "COM7", (True, False)),
        ((True, False, True), "", (True, False)),
    ],
)
def test_firmware_link_rules_live_in_the_flight_controller(
    link_state: tuple[bool, bool, bool], device: str, expected: tuple[bool, bool]
) -> None:
    """
    The facade alone decides whether the link can be flashed.

    GIVEN: A MAVLink, bootloader-only, absent, network or incomplete connection.
    WHEN: The link queries are read.
    THEN: Any link counts as present, but only a direct serial device can be flashed.
    """
    has_master, bootloader_only, has_comport = link_state
    connection = _Connection(device)
    connection.master = _Master() if has_master else None  # type: ignore[assignment]
    connection.bootloader_only = bootloader_only
    connection.comport = object() if has_comport else None  # type: ignore[assignment]
    controller = FlightController(
        connection_manager=connection,  # type: ignore[arg-type]
        params_manager=_Params(),  # type: ignore[arg-type]
        commands_manager=_Commands(),  # type: ignore[arg-type]
        files_manager=object(),  # type: ignore[arg-type]
    )

    assert (controller.has_firmware_link, controller.can_flash_firmware) == expected


def test_bootloader_only_cancellation_neither_reboots_via_mavlink_nor_reconnects(tmp_path: Path) -> None:
    """
    A board already in its bootloader is flashed without MAVLink reboot or recovery reconnect.

    GIVEN: A bootloader-only connection without a MAVLink master
    WHEN: The user declines final confirmation
    THEN: The cancellation is reported, no MAVLink reboot command was sent and no reconnect was attempted
    """
    connection = _Connection()
    connection.master = None  # type: ignore[assignment]
    connection.bootloader_only = True
    commands = _Commands()
    controller = FlightController(
        connection_manager=connection,  # type: ignore[arg-type]
        params_manager=_Params(),  # type: ignore[arg-type]
        commands_manager=commands,  # type: ignore[arg-type]
        files_manager=object(),  # type: ignore[arg-type]
    )
    path = tmp_path / "firmware.apj"
    path.write_bytes(apj(b"abcd"))

    with pytest.raises(fw.FirmwareUploadCancelledError, match="not confirmed"):
        controller.upload_apj_firmware(
            path,
            expected_firmware_sha256=trusted_digest(b"abcd"),
            serial_factory=lambda *_args: FakeBootloaderTransport(),
            confirmation_requested=lambda *_args: False,
        )

    assert not commands.calls
    assert not connection.reconnected


def test_bootloader_only_cancellation_releases_the_rebooted_board(tmp_path: Path) -> None:
    """
    A declined upload reboots the board out of its bootloader, so the stale connection is released.

    GIVEN: A bootloader-only connection
    WHEN: The user declines final confirmation and the bootloader reboots the board
    THEN: The connection is disconnected so Upload cannot be offered for a board that left its bootloader
    """
    connection = _Connection()
    connection.master = None  # type: ignore[assignment]
    connection.bootloader_only = True
    controller = FlightController(
        connection_manager=connection,  # type: ignore[arg-type]
        params_manager=_Params(),  # type: ignore[arg-type]
        commands_manager=_Commands(),  # type: ignore[arg-type]
        files_manager=object(),  # type: ignore[arg-type]
    )
    path = tmp_path / "firmware.apj"
    path.write_bytes(apj(b"abcd"))
    transport = FakeBootloaderTransport()

    with pytest.raises(fw.FirmwareUploadCancelledError):
        controller.upload_apj_firmware(
            path,
            expected_firmware_sha256=trusted_digest(b"abcd"),
            serial_factory=lambda *_args: transport,
            confirmation_requested=lambda *_args: False,
        )

    assert transport.rebooted
    assert connection.disconnected


@pytest.mark.parametrize("usb_transition", _USB_TRANSITIONS)
@pytest.mark.parametrize("matching_board", [True, False], ids=["matching-board", "different-board"])
def test_bootloader_only_upload_reconnects_to_reenumerated_application(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, usb_transition: _UsbTransition, matching_board: bool
) -> None:
    """
    Uploads that start in the bootloader can reconnect to firmware with a different USB serial.

    GIVEN: A supported controller whose only connection is to its bootloader
    WHEN: The firmware is flashed and the application appears on a different serial port
    THEN: Only an application reporting the expected board ID remains connected and is saved for startup
    """
    bootloader_port = ListPortInfo(usb_transition.bootloader_device)
    bootloader_port.location = "1-3:x.2"
    bootloader_port.serial_number = usb_transition.bootloader_serial
    bootloader_port.vid, bootloader_port.pid = usb_transition.bootloader_usb_id
    firmware_port = ListPortInfo(usb_transition.application_device)
    firmware_port.location = "1-3:x.0"
    firmware_port.serial_number = "FC-serial"
    ports = [bootloader_port]
    monkeypatch.setattr(bl.serial.tools.list_ports, "comports", lambda: ports)

    class ReenumeratingTransport(FakeBootloaderTransport):
        """The application port replaces the bootloader port once the board reboots."""

        def write(self, data: bytes) -> int:
            written = super().write(data)
            if data[:1] == bl.REBOOT:
                ports[:] = [firmware_port]
            return written

    elapsed = 0.0

    def advance_time(delay: float) -> None:
        nonlocal elapsed
        elapsed += delay

    class ApplicationConnection(_Connection):
        """Report the application board ID after connecting to its serial port."""

        def connect(self, device: str, **kwargs: object) -> str:
            error = super().connect(device, **kwargs)
            self.bootloader_only = False
            self.info.apj_board_id = str(usb_transition.board_id if matching_board else 42)
            return error

    connection = ApplicationConnection(device=usb_transition.bootloader_device)
    connection.master = None  # type: ignore[assignment]
    connection.bootloader_only = True
    connection.bootloader_device_identity = bl.capture_serial_device_identity(bootloader_port.device)
    connection.info.apj_board_id = str(usb_transition.board_id)
    controller = FlightController(
        connection_manager=connection,  # type: ignore[arg-type]
        params_manager=_Params(),  # type: ignore[arg-type]
        commands_manager=_Commands(),  # type: ignore[arg-type]
        files_manager=object(),  # type: ignore[arg-type]
        clock=lambda: elapsed,
        sleep=advance_time,
    )
    path = tmp_path / "firmware.apj"
    path.write_bytes(apj(b"abcd", board_id=usb_transition.board_id))
    ProgramSettings.store_last_successful_connection("COM5", 57600)

    def upload() -> None:
        controller.upload_apj_firmware(
            path,
            expected_firmware_sha256=hashlib.sha256(path.read_bytes()).hexdigest(),
            serial_factory=lambda *_args: ReenumeratingTransport(board_id=usb_transition.board_id),
            confirmation_requested=lambda *_args: True,
        )

    if matching_board:
        upload()
        assert controller.can_flash_firmware
        assert ProgramSettings.get_last_successful_connection() == (usb_transition.application_device, 921600)
    else:
        with pytest.raises(fw.FirmwareIdentityError, match="reconnected board_id 42"):
            upload()
        assert ProgramSettings.get_last_successful_connection() == ("COM5", 57600)
        assert not controller.has_firmware_link
        assert not controller.can_flash_firmware
    assert connection.reconnect_device == usb_transition.application_device


@pytest.mark.parametrize("reconnect_after_swap", [False, True], ids=["retry", "explicit-reconnect"])
def test_bootloader_only_retry_refuses_a_replacement_until_explicit_reconnect(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, reconnect_after_swap: bool
) -> None:
    """
    Bootloader-only uploads stay bound to the controller accepted at Connect.

    GIVEN: A bootloader-only controller is replaced by the same model on the same port during an upload.
    WHEN: The uploader refuses the replacement and the user retries.
    THEN: The replacement cannot reach confirmation unless the user explicitly connects to it first.
    """
    original = ListPortInfo("COM7")
    original.location = "1-3:x.0"
    original.serial_number = "original"
    original.vid, original.pid = (0x26AC, 0x0011)
    replacement = ListPortInfo(original.device)
    replacement.location = original.location
    replacement.serial_number = "replacement"
    replacement.vid, replacement.pid = original.vid, original.pid
    ports = [original]
    monkeypatch.setattr(bl.serial.tools.list_ports, "comports", lambda: ports)
    monkeypatch.setattr(
        "ardupilot_methodic_configurator.backend_flightcontroller.capture_serial_device_identity",
        bl.capture_serial_device_identity,
    )
    connection = FlightControllerConnection(info=FlightControllerInfo(), serial_port_discovery=FakeSerialPortDiscovery())

    def silent_mavlink_port(**_kwargs: object) -> str:
        monkeypatch.setattr(connection, "_heartbeat_missing", True)
        return "no heartbeat"

    monkeypatch.setattr(connection, "create_connection_with_retry", silent_mavlink_port)
    monkeypatch.setattr(
        "ardupilot_methodic_configurator.backend_flightcontroller_connection.open_serial_transport",
        lambda *_args: FakeBootloaderTransport(),
    )
    controller = FlightController(connection_manager=connection, sleep=lambda _delay: None)
    assert controller.connect(original.device, allow_bootloader=True) == ""
    path = tmp_path / "firmware.apj"
    path.write_bytes(apj(b"abcd"))
    serial_factory = MagicMock(side_effect=lambda *_args: FakeBootloaderTransport())
    confirm = MagicMock(return_value=False)

    def swap_boards(stage: fw.UploadStage, _completed: int, _total: int) -> None:
        if stage == fw.UploadStage.ENTERING_BOOTLOADER:
            ports[:] = [replacement]

    def upload(progress_callback: bl.ProgressCallback | None = None) -> None:
        controller.upload_apj_firmware(
            path,
            expected_firmware_sha256=trusted_digest(b"abcd"),
            serial_factory=serial_factory,
            confirmation_requested=confirm,
            progress_callback=progress_callback,
        )

    with pytest.raises(fw.FirmwareBootloaderRecoveryError, match="cannot uniquely locate"):
        upload(swap_boards)
    serial_factory.assert_not_called()
    confirm.assert_not_called()

    if reconnect_after_swap:
        assert controller.connect(replacement.device, allow_bootloader=True) == ""
        with pytest.raises(fw.FirmwareUploadCancelledError, match="not confirmed"):
            upload()
        confirm.assert_called_once()
    else:
        with pytest.raises(fw.FirmwareBootloaderRecoveryError, match="cannot uniquely locate"):
            upload()
        serial_factory.assert_not_called()
        confirm.assert_not_called()


def test_reconnect_timeout_clears_rebooted_bootloader_link(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """
    An application port that never appears leaves no active firmware link after a successful flash.

    GIVEN: A bootloader-only controller that can be flashed, with no resolvable application port after reboot.
    WHEN: The upload succeeds but reconnect times out before it can open a port.
    THEN: The reconnect error is reported and the old board is no longer shown as connected or flashable.
    """
    connection = FlightControllerConnection(info=FlightControllerInfo(), serial_port_discovery=FakeSerialPortDiscovery())
    elapsed = 0.0

    def advance_time(delay: float) -> None:
        nonlocal elapsed
        elapsed += delay

    def missing_application_port(*_args: object, **_kwargs: object) -> str:
        msg = "application port did not appear"
        raise OSError(msg)

    monkeypatch.setattr(
        "ardupilot_methodic_configurator.backend_flightcontroller.resolve_bootloader_application_device",
        missing_application_port,
    )
    controller = FlightController(connection_manager=connection, clock=lambda: elapsed, sleep=advance_time)
    connection.comport = ListPortInfo("COM7")
    connection.bootloader_only = True
    connection.info.apj_board_id = "9"
    path = tmp_path / "firmware.apj"
    path.write_bytes(apj(b"abcd"))
    transport = FakeBootloaderTransport()

    with pytest.raises(fw.FirmwareReconnectError, match="application port did not appear"):
        controller.upload_apj_firmware(
            path,
            expected_firmware_sha256=trusted_digest(b"abcd"),
            serial_factory=lambda *_args: transport,
            confirmation_requested=lambda *_args: True,
        )

    assert transport.rebooted
    assert not controller.has_firmware_link
    assert not controller.can_flash_firmware
    assert not controller.info.apj_board_id


@pytest.mark.parametrize(
    ("initial_link", "location", "candidates", "expected"),
    [
        pytest.param(
            (True, 7000),
            "1-3:x.0",
            (("1-3:x.0", "changed"), ("1-3:x.1", "original")),
            "COM12",
            id="strict-match-wins",
        ),
        pytest.param(
            (True, 7000),
            "1-3:x.0",
            (("1-3:x.2", "changed"), ("1-3:x.0", "changed")),
            "COM12",
            id="dual-cdc-application-prefers-matching-interface",
        ),
        pytest.param((False, 7000), "1-3:x.0", (("1-3:x.1", "changed"),), None, id="started-in-application"),
        pytest.param((True, 1063), "1-3:x.0", (("1-3:x.1", "changed"),), None, id="unlisted-board"),
        pytest.param((True, 7000), "", (("1-3:x.1", "changed"),), None, id="unknown-location"),
        pytest.param((True, 7000), "1-3:x.0", (("1-4:x.1", "changed"),), None, id="different-usb-location"),
        pytest.param(
            (True, 7000),
            "1-3:x.0",
            (("1-3:x.1", "changed"), ("1-3:x.2", "changed")),
            None,
            id="ambiguous-ports-at-same-location",
        ),
        pytest.param(
            (True, 7000),
            "1-3:x.0",
            (("1-3:x.1", "original"), ("1-3:x.2", "original"), ("1-3:x.0", "changed")),
            None,
            id="ambiguous-strict-match-must-not-select-different-serial",
        ),
        pytest.param(
            (True, 7000),
            "1-3:x.0",
            (("1-4:x.0", "original"), ("1-3:x.1", "changed")),
            "COM12",
            id="duplicate-serial-at-another-location-does-not-block-fallback",
        ),
    ],
)
def test_post_flash_port_resolution_prefers_usb_identity_and_limits_fallback(
    monkeypatch: pytest.MonkeyPatch,
    initial_link: tuple[bool, int],
    location: str,
    candidates: tuple[tuple[str, str], ...],
    expected: str | None,
) -> None:
    """
    Reconnecting after a flash preserves strict USB matching whenever possible.

    GIVEN: The captured USB identity and the serial ports reported after reboot
    WHEN: The uploader looks for the application port
    THEN: It prefers the strict match and only permits an unambiguous fallback at the original
        physical location for a listed board that started in the bootloader
    """
    ports = []
    for index, (candidate_location, serial_number) in enumerate(candidates, start=11):
        port = ListPortInfo(f"COM{index}")
        port.location = candidate_location
        port.serial_number = serial_number
        ports.append(port)
    monkeypatch.setattr(bl.serial.tools.list_ports, "comports", lambda: ports)
    identity = bl.SerialDeviceIdentity(location=location, serial_number="original")
    bootloader_only, board_id = initial_link
    resolve = _BootloaderOnlyRules(bootloader_only).application_resolver(board_id)

    if expected is None:
        with pytest.raises(OSError, match="cannot uniquely locate"):
            resolve("COM9", identity)
    else:
        assert resolve("COM9", identity) == expected


@pytest.mark.parametrize(
    ("active", "rebooted", "released"),
    [(True, True, True), (True, False, False), (False, True, False)],
)
def test_only_a_rebooted_bootloader_only_board_releases_its_link(active: bool, rebooted: bool, released: bool) -> None:
    """
    A failed upload releases the link only when it rebooted a bootloader-only board.

    GIVEN: A failed upload that may have rebooted the board.
    WHEN: The rules decide whether the connection must be released.
    THEN: Only a bootloader-only board that left its bootloader is released.
    """
    assert _BootloaderOnlyRules(active).releases_link(bootloader_rebooted=rebooted) is released


def test_facade_recovers_connection_after_declined_confirmation(tmp_path: Path) -> None:
    """
    Safe cancellation preserves the existing configuration session.

    GIVEN: A connected controller with cached parameters shared by AMC.
    WHEN: The user declines final confirmation and the controller safely reconnects.
    THEN: No flash is written and the original parameter dictionary is restored in place.
    """
    connection = _Connection()
    transport = FakeBootloaderTransport()
    params = _Params()
    params.fc_parameters = {"ROLL_P": 0.2}
    shared_parameters = params.fc_parameters
    controller = FlightController(
        connection_manager=connection,  # type: ignore[arg-type]
        params_manager=params,  # type: ignore[arg-type]
        commands_manager=_Commands(),  # type: ignore[arg-type]
        files_manager=object(),  # type: ignore[arg-type]
    )
    path = tmp_path / "firmware.apj"
    path.write_bytes(apj(b"abcd"))

    with pytest.raises(fw.FirmwareUploadCancelledError, match="not confirmed"):
        controller.upload_apj_firmware(
            path,
            expected_firmware_sha256=trusted_digest(b"abcd"),
            serial_factory=lambda *_args: transport,
            confirmation_requested=lambda *_args: False,
        )

    assert transport.rebooted
    assert connection.reconnected
    assert transport.flash == b""
    assert controller.fc_parameters is shared_parameters
    assert shared_parameters == {"ROLL_P": 0.2}


@pytest.fixture(name="recovery_controller")
def recovery_controller_fixture() -> FlightController:
    """Construct the recovery boundary around in-memory connection and parameter managers."""
    return FlightController(
        connection_manager=_Connection(),  # type: ignore[arg-type]
        params_manager=_Params(),  # type: ignore[arg-type]
        commands_manager=_Commands(),  # type: ignore[arg-type]
        files_manager=object(),  # type: ignore[arg-type]
    )


@pytest.mark.parametrize(
    ("entered", "rebooted", "recovery_failed"),
    [(False, True, False), (True, False, False), (True, True, True)],
)
def test_abort_recovery_requires_bootloader_entry_and_confirmed_safe_reboot(
    recovery_controller: FlightController, entered: bool, rebooted: bool, recovery_failed: bool
) -> None:
    """
    Recovery cannot reconnect an unentered or unsafe bootloader.

    GIVEN: Missing bootloader entry, an unconfirmed reboot, or a bootloader recovery failure.
    WHEN: Recovery is requested directly without flashing.
    THEN: No reconnect is attempted and no cached parameters are restored.
    """
    error = (
        fw.FirmwareBootloaderRecoveryError("unsafe reboot")
        if recovery_failed
        else fw.FirmwareUploadCancelledError("cancelled")
    )
    reconnect = MagicMock(return_value="")
    if not entered:
        recovery_controller.fc_parameters.update({"ROLL_P": 0.1})
    unchanged_parameters = recovery_controller.fc_parameters.copy()

    recovery_controller._recover_after_firmware_upload_abort(
        error,
        bootloader_entered=entered,
        bootloader_rebooted=rebooted,
        reconnect=reconnect,
        connected_board_id=9,
        previous_parameters={"ROLL_P": 0.2},
    )

    reconnect.assert_not_called()
    assert recovery_controller.fc_parameters == unchanged_parameters


def test_safe_cancel_recovery_restores_the_shared_parameter_cache_without_flashing(
    recovery_controller: FlightController,
) -> None:
    """
    Safe cancellation recovery is independently testable without APJ or serial I/O.

    GIVEN: An unchanged controller after an acknowledged safe reboot.
    WHEN: Identity-bound reconnection succeeds after cancellation.
    THEN: The original parameters are restored and the verified port is remembered for startup.
    """
    error = fw.FirmwareUploadCancelledError("cancelled")
    shared_parameters = recovery_controller.fc_parameters
    previous_parameters = {"ROLL_P": 0.2}
    reconnect = MagicMock(return_value="")
    ProgramSettings.store_last_successful_connection("COM5", 57600)

    recovery_controller._recover_after_firmware_upload_abort(
        error,
        bootloader_entered=True,
        bootloader_rebooted=True,
        reconnect=reconnect,
        connected_board_id=9,
        previous_parameters=previous_parameters,
    )

    reconnect.assert_called_once_with()
    assert recovery_controller.fc_parameters is shared_parameters
    assert shared_parameters == previous_parameters
    assert previous_parameters == {"ROLL_P": 0.2}
    assert ProgramSettings.get_last_successful_connection() == ("COM7", 921600)


@pytest.mark.parametrize(("reconnect_error", "board_id"), [("no USB", "9"), ("", "42"), ("", "")])
def test_cancel_recovery_reports_failure_without_reusing_parameters(
    recovery_controller: FlightController, reconnect_error: str, board_id: str
) -> None:
    """
    Failed reconnection or missing/mismatched identity prevents cache restoration.

    GIVEN: An acknowledged safe abort followed by reconnect failure or an invalid board ID.
    WHEN: Cancellation recovery runs directly.
    THEN: The error retains the cancellation cause and any mismatched board is disconnected.
    """
    error = fw.FirmwareUploadCancelledError("cancelled")
    recovery_controller.info.apj_board_id = board_id
    reconnect = MagicMock(return_value=reconnect_error)
    failure_type = fw.FirmwareConnectionError if reconnect_error else fw.FirmwareIdentityError
    ProgramSettings.store_last_successful_connection("COM5", 57600)

    with pytest.raises(failure_type, match="Restart AMC") as failure:
        recovery_controller._recover_after_firmware_upload_abort(
            error,
            bootloader_entered=True,
            bootloader_rebooted=True,
            reconnect=reconnect,
            connected_board_id=9,
            previous_parameters={"ROLL_P": 0.2},
        )

    reconnect.assert_called_once_with()
    assert failure.value.__cause__ is error
    assert not recovery_controller.fc_parameters
    assert ProgramSettings.get_last_successful_connection() == ("COM5", 57600)
    if not reconnect_error:
        assert recovery_controller.master is None


@pytest.mark.parametrize(("reconnect_error", "board_id"), [("", "9"), ("no USB", "9"), ("", "42")])
def test_non_cancellation_abort_reconnects_safely_without_restoring_cached_parameters(
    recovery_controller: FlightController, reconnect_error: str, board_id: str
) -> None:
    """
    Recovery after a rejected upload never treats the application state as reusable.

    GIVEN: A non-cancellation error following an acknowledged safe bootloader reboot.
    WHEN: Recovery attempts reconnection.
    THEN: The cache remains empty, a mismatched board is disconnected, and only a verified port is saved.
    """
    error = fw.FirmwareCompatibilityError("wrong image")
    reconnect = MagicMock(return_value=reconnect_error)
    recovery_controller.info.apj_board_id = board_id
    ProgramSettings.store_last_successful_connection("COM5", 57600)

    recovery_controller._recover_after_firmware_upload_abort(
        error,
        bootloader_entered=True,
        bootloader_rebooted=True,
        reconnect=reconnect,
        connected_board_id=9,
        previous_parameters={"ROLL_P": 0.2},
    )

    reconnect.assert_called_once_with()
    assert not recovery_controller.fc_parameters
    assert str(error) == "wrong image"
    saved_connection = ("COM7", 921600) if not reconnect_error and board_id == "9" else ("COM5", 57600)
    assert ProgramSettings.get_last_successful_connection() == saved_connection
    if board_id != "9":
        assert recovery_controller.master is None


def test_cancelling_before_bootloader_entry_preserves_connection_and_parameters(tmp_path: Path) -> None:
    """
    Immediate cancellation makes no changes to the controller session.

    GIVEN: A connected controller and cached parameters.
    WHEN: Cancellation is requested before bootloader entry.
    THEN: The connection and parameter cache remain unchanged.
    """
    connection = _Connection()
    params = _Params()
    params.fc_parameters = {"ROLL_P": 0.2}
    commands = _Commands()
    controller = FlightController(
        connection_manager=connection,  # type: ignore[arg-type]
        params_manager=params,  # type: ignore[arg-type]
        commands_manager=commands,  # type: ignore[arg-type]
        files_manager=object(),  # type: ignore[arg-type]
    )
    path = tmp_path / "firmware.apj"
    path.write_bytes(apj(b"abcd"))

    with pytest.raises(fw.FirmwareUploadCancelledError, match="before entering"):
        controller.upload_apj_firmware(
            path,
            expected_firmware_sha256=trusted_digest(b"abcd"),
            cancellation_requested=lambda: True,
            confirmation_requested=lambda *_args: True,
        )

    assert not connection.disconnected
    assert not connection.reconnected
    assert controller.fc_parameters == {"ROLL_P": 0.2}
    assert not commands.calls


def test_failed_cancellation_reconnect_is_a_failure_without_restoring_parameters(tmp_path: Path) -> None:
    """
    Failed recovery cannot be treated as a safe return to AMC.

    GIVEN: An upload cancelled before erase and an unsuccessful controller reconnect.
    WHEN: The cancellation recovery finishes.
    THEN: A failure requests restart and the invalid parameter cache stays empty.
    """
    connection = _Connection()
    params = _Params()
    params.fc_parameters = {"ROLL_P": 0.2}
    controller = FlightController(
        connection_manager=connection,  # type: ignore[arg-type]
        params_manager=params,  # type: ignore[arg-type]
        commands_manager=_Commands(),  # type: ignore[arg-type]
        files_manager=object(),  # type: ignore[arg-type]
    )
    path = tmp_path / "firmware.apj"
    path.write_bytes(apj(b"abcd"))
    transport = FakeBootloaderTransport()
    with (
        patch(
            "ardupilot_methodic_configurator.backend_flightcontroller._BootloaderReconnector.__call__", return_value="no USB"
        ),
        pytest.raises(fw.FirmwareConnectionError, match="Restart AMC") as error,
    ):
        controller.upload_apj_firmware(
            path,
            expected_firmware_sha256=trusted_digest(b"abcd"),
            serial_factory=lambda *_args: transport,
            confirmation_requested=lambda *_args: False,
        )

    assert isinstance(error.value.__cause__, fw.FirmwareUploadCancelledError)
    assert not controller.fc_parameters
    assert transport.rebooted
    assert transport.flash == b""


def test_cancellation_does_not_restore_parameters_for_a_different_reconnected_board(tmp_path: Path) -> None:
    """
    Cached parameters must never be transferred to another controller.

    GIVEN: An upload cancelled before erase.
    WHEN: The reconnected controller reports a different board ID.
    THEN: AMC reports an identity failure and leaves cached parameters empty.
    """
    connection = _Connection()
    params = _Params()
    params.fc_parameters = {"ROLL_P": 0.2}
    controller = FlightController(
        connection_manager=connection,  # type: ignore[arg-type]
        params_manager=params,  # type: ignore[arg-type]
        commands_manager=_Commands(),  # type: ignore[arg-type]
        files_manager=object(),  # type: ignore[arg-type]
    )
    path = tmp_path / "firmware.apj"
    path.write_bytes(apj(b"abcd"))
    transport = FakeBootloaderTransport()

    def reconnect() -> str:
        connection.info.apj_board_id = "42"
        return ""

    with (
        patch(
            "ardupilot_methodic_configurator.backend_flightcontroller._BootloaderReconnector.__call__", side_effect=reconnect
        ),
        pytest.raises(fw.FirmwareIdentityError, match="Restart AMC"),
    ):
        controller.upload_apj_firmware(
            path,
            expected_firmware_sha256=trusted_digest(b"abcd"),
            serial_factory=lambda *_args: transport,
            confirmation_requested=lambda *_args: False,
        )

    assert not controller.fc_parameters
    assert transport.flash == b""


def test_facade_refuses_a_different_bootloader_and_recovers(tmp_path: Path) -> None:
    connection = _Connection()
    connection.info.apj_board_id = "42"
    transport = FakeBootloaderTransport(board_id=9)
    controller = FlightController(
        connection_manager=connection,  # type: ignore[arg-type]
        params_manager=_Params(),  # type: ignore[arg-type]
        commands_manager=_Commands(),  # type: ignore[arg-type]
        files_manager=object(),  # type: ignore[arg-type]
    )
    path = tmp_path / "firmware.apj"
    path.write_bytes(apj(b"abcd"))

    with pytest.raises(fw.FirmwareTargetMismatchError, match="differs from connected"):
        controller.upload_apj_firmware(
            path,
            expected_firmware_sha256=trusted_digest(b"abcd"),
            serial_factory=lambda *_args: transport,
            confirmation_requested=lambda *_args: True,
        )

    assert transport.rebooted
    assert connection.reconnected


def test_facade_recovers_after_confirmation_callback_error(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A GUI callback failure before erase must not strand the board in bootloader mode."""
    connection = _Connection()
    transport = FakeBootloaderTransport()
    controller = FlightController(
        connection_manager=connection,  # type: ignore[arg-type]
        params_manager=_Params(),  # type: ignore[arg-type]
        commands_manager=_Commands(),  # type: ignore[arg-type]
        files_manager=object(),  # type: ignore[arg-type]
    )
    path = tmp_path / "firmware.apj"
    path.write_bytes(apj(b"abcd"))
    monkeypatch.setattr(
        "ardupilot_methodic_configurator.backend_flightcontroller.capture_serial_device_identity",
        lambda _device: None,
    )
    monkeypatch.setattr(
        "ardupilot_methodic_configurator.backend_flightcontroller.has_stable_bootloader_device_identity",
        lambda *_args: True,
    )

    def raise_from_confirmation(*_args: object) -> bool:
        msg = "confirmation UI failed"
        raise RuntimeError(msg)

    with pytest.raises(RuntimeError, match="confirmation UI failed"):
        controller.upload_apj_firmware(
            path,
            expected_firmware_sha256=trusted_digest(b"abcd"),
            serial_factory=lambda *_args: transport,
            confirmation_requested=raise_from_confirmation,
        )

    assert transport.rebooted
    assert connection.reconnected


def test_facade_does_not_attempt_mavlink_reconnect_without_a_bootloader_reboot(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    connection = _Connection()
    controller = FlightController(
        connection_manager=connection,  # type: ignore[arg-type]
        params_manager=_Params(),  # type: ignore[arg-type]
        commands_manager=_Commands(),  # type: ignore[arg-type]
        files_manager=object(),  # type: ignore[arg-type]
    )
    path = tmp_path / "firmware.apj"
    path.write_bytes(apj(b"abcd"))

    def unavailable_upload(
        backend: bl.FlightControllerBootloaderBackend, *_args: object, **_kwargs: object
    ) -> fw.BootloaderInfo:
        assert backend._enter_bootloader is not None
        backend._enter_bootloader()
        msg = "power-cycle the flight controller before reconnecting"
        raise fw.FirmwareBootloaderRecoveryError(msg)

    monkeypatch.setattr(bl.FlightControllerBootloaderBackend, "upload", unavailable_upload)

    with pytest.raises(fw.FirmwareBootloaderRecoveryError, match="power-cycle"):
        controller.upload_apj_firmware(
            path,
            expected_firmware_sha256=trusted_digest(b"abcd"),
            confirmation_requested=lambda *_args: True,
        )

    assert connection.disconnected
    assert not connection.reconnected


def test_facade_does_not_reboot_or_reconnect_after_programming_failure(
    tmp_path: Path,
) -> None:
    """A programming failure must leave recovery to the bootloader safety check."""

    class ProgrammingFailureTransport(FakeBootloaderTransport):
        """Fail the first internal-flash programming command."""

        def write(self, data: bytes) -> int:
            if data[:1] == bl.PROG_MULTI:
                msg = "programming write failed"
                raise OSError(msg)
            return super().write(data)

    connection = _Connection()
    transport = ProgrammingFailureTransport()
    controller = FlightController(
        connection_manager=connection,  # type: ignore[arg-type]
        params_manager=_Params(),  # type: ignore[arg-type]
        commands_manager=_Commands(),  # type: ignore[arg-type]
        files_manager=object(),  # type: ignore[arg-type]
    )
    path = tmp_path / "firmware.apj"
    path.write_bytes(apj(b"abcd"))

    with pytest.raises(fw.BootloaderProtocolError, match=r"programming write failed.*incomplete.*power-cycle"):
        controller.upload_apj_firmware(
            path,
            expected_firmware_sha256=trusted_digest(b"abcd"),
            serial_factory=lambda *_args: transport,
            confirmation_requested=lambda *_args: True,
        )

    assert not transport.rebooted
    assert not connection.reconnected


def test_client_preserves_recovery_guidance_for_empty_argument_exceptions() -> None:
    class EmptyMessageFailureTransport(FakeBootloaderTransport):
        """Raise an exception with no message during programming."""

        def write(self, data: bytes) -> int:
            if data[:1] == bl.PROG_MULTI:
                raise RuntimeError
            return super().write(data)

    with pytest.raises(RuntimeError, match="power-cycle"):
        bl.BootloaderClient(EmptyMessageFailureTransport()).upload(
            fw.parse_apj(apj(b"abcd")), confirmation_requested=lambda *_args: True
        )


def test_recovery_guidance_preserves_oserror_text_and_errno() -> None:
    error = OSError(5, "Input/output error")

    bl._append_recovery_message(error, "power-cycle the flight controller")  # pylint: disable=protected-access

    assert error.errno == 5
    assert error.strerror == "Input/output error; power-cycle the flight controller"
    assert str(error) == "[Errno 5] Input/output error; power-cycle the flight controller"
