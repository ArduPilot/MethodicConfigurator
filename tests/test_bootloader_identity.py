#!/usr/bin/env python3

"""
Regression tests for bootloader device identity resolution.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

import sys
from pathlib import Path
from unittest.mock import Mock

import pytest
from serial.tools.list_ports_common import ListPortInfo

from ardupilot_methodic_configurator import backend_flightcontroller_bootloader as bl


def _px4_fmuv5_port(
    *, device: str = "COM9", location: str = "1-3:x.0", serial_number: str | None = "PX4-serial"
) -> ListPortInfo:
    """Model the legacy FMUv5 USB port observed during controller reboot."""
    port = ListPortInfo(device)
    port.location = location
    port.serial_number = serial_number
    port.vid, port.pid = (0x26AC, 0x0032)
    return port


@pytest.mark.parametrize("bootloader_serial", ["PX4-serial", None], ids=["changed-serial", "missing-serial"])
def test_fmuv5_upload_finds_legacy_bootloader_at_same_usb_location(
    bootloader_serial: str | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    An FMUv5 legacy bootloader can change its USB serial and COM port.

    GIVEN: Board ID 50 reappears at the captured USB location with PX4 VID/PID 26ac:0032.
    WHEN: Upload discovery resolves the new port.
    THEN: Both matching rules use the same port enumeration and reconnect matching stays strict.
    """
    identity = bl.SerialDeviceIdentity(location="1-3:x.0", serial_number="FC-serial")
    bootloader = _px4_fmuv5_port(serial_number=bootloader_serial)
    enumerate_ports = Mock(return_value=[bootloader])
    monkeypatch.setattr(bl.serial.tools.list_ports, "comports", enumerate_ports)

    assert bl.resolve_bootloader_upload_device("COM11", identity, expected_board_id=50) == "COM9"
    enumerate_ports.assert_called_once_with()
    with pytest.raises(OSError, match="cannot uniquely"):
        bl.resolve_bootloader_device("COM11", identity)


@pytest.mark.parametrize(
    "condition", ["different-board", "different-usb-id", "different-location", "no-location", "ambiguous"]
)
@pytest.mark.parametrize(
    "bootloader_board",
    [
        pytest.param((11, (0x26AC, 0x0012)), id="fmuv4"),
        pytest.param((50, (0x26AC, 0x0032)), id="pixhawk4"),
        pytest.param((7000, (0x3163, 0x004C)), id="cuav-7-nano"),
    ],
)
def test_legacy_bootloader_upload_rejects_untrusted_or_ambiguous_fallback(
    condition: str, monkeypatch: pytest.MonkeyPatch, bootloader_board: tuple[int, tuple[int, int]]
) -> None:
    """
    A changed USB serial is accepted only with specific, unambiguous hardware evidence.

    GIVEN: The board ID, bootloader USB ID, physical location, or uniqueness check fails.
    WHEN: Upload discovery tries to resolve the bootloader.
    THEN: It refuses to choose a serial port.
    """
    board_id, usb_id = bootloader_board
    identity = bl.SerialDeviceIdentity(location="" if condition == "no-location" else "1-3:x.0", serial_number="FC-serial")
    port = ListPortInfo("COM9")
    port.location = "1-4:x.0" if condition == "different-location" else "1-3:x.0"
    port.serial_number = "0"
    port.vid, port.pid = usb_id
    if condition == "different-usb-id":
        port.pid = usb_id[1] + 1
    ports = [port]
    if condition == "ambiguous":
        other = ListPortInfo("COM12")
        other.location = "1-3:x.2"
        other.serial_number = "0"
        other.vid, other.pid = usb_id
        ports.append(other)
    monkeypatch.setattr(bl.serial.tools.list_ports, "comports", lambda: ports)

    with pytest.raises(OSError, match="cannot uniquely"):
        bl.resolve_bootloader_upload_device(
            "COM11", identity, expected_board_id=9 if condition == "different-board" else board_id
        )


def test_bootloader_port_refuses_a_partial_usb_identity_match(monkeypatch: pytest.MonkeyPatch) -> None:
    """
    A bootloader port must match every captured USB identity attribute.

    GIVEN: A controller was captured with both a USB location and serial number
    WHEN: Only one of those attributes matches a re-enumerated port
    THEN: The stale or different controller is rejected
    """
    port = ListPortInfo("COM11")
    port.location = "1-2.3"
    port.serial_number = "FC-other"
    monkeypatch.setattr(bl.serial.tools.list_ports, "comports", lambda: [port])

    identity = bl.SerialDeviceIdentity(location="1-2.3", serial_number="FC-123")

    with pytest.raises(OSError, match="cannot uniquely"):
        bl.resolve_bootloader_device("COM7", identity)


def test_bootloader_port_refuses_an_ambiguous_macos_dual_cdc_match(monkeypatch: pytest.MonkeyPatch) -> None:
    """An application-port interface identifier cannot safely identify a bootloader port."""
    mavlink_port = ListPortInfo("/dev/cu.usbmodem14101")
    mavlink_port.location = "1-2.3"
    mavlink_port.serial_number = "FC-123"
    mavlink_port.interface = "0"
    console_port = ListPortInfo("/dev/cu.usbmodem14102")
    console_port.location = "1-2.3"
    console_port.serial_number = "FC-123"
    console_port.interface = "2"
    monkeypatch.setattr(bl.serial.tools.list_ports, "comports", lambda: [mavlink_port, console_port])

    identity = bl.SerialDeviceIdentity(location="1-2.3", serial_number="FC-123")

    with pytest.raises(OSError, match="cannot uniquely"):
        bl.resolve_bootloader_device("/dev/cu.usbmodem14101", identity)


def test_bootloader_port_matches_linux_interface_qualified_location(monkeypatch: pytest.MonkeyPatch) -> None:
    """A second Linux CDC interface still maps to the same bootloader device."""
    bootloader_port = ListPortInfo("/dev/ttyACM0")
    bootloader_port.location = "1-2.3:1.0"
    bootloader_port.serial_number = "FC-123"
    bootloader_port.interface = None
    monkeypatch.setattr(bl.serial.tools.list_ports, "comports", lambda: [bootloader_port])

    identity = bl.SerialDeviceIdentity(location="1-2.3:1.2", serial_number="FC-123")

    assert bl.resolve_bootloader_device("/dev/ttyACM1", identity) == "/dev/ttyACM0"


def test_application_port_prefers_an_exact_interface_qualified_location(monkeypatch: pytest.MonkeyPatch) -> None:
    """A dual-CDC application reconnects to the originally selected port."""
    mavlink_port = ListPortInfo("/dev/ttyACM0")
    mavlink_port.location = "1-2.3:1.0"
    mavlink_port.serial_number = "FC-123"
    mavlink_port.interface = None
    console_port = ListPortInfo("/dev/ttyACM1")
    console_port.location = "1-2.3:1.2"
    console_port.serial_number = "FC-123"
    console_port.interface = None
    monkeypatch.setattr(bl.serial.tools.list_ports, "comports", lambda: [mavlink_port, console_port])

    identity = bl.SerialDeviceIdentity(location="1-2.3:1.0", serial_number="FC-123")

    assert bl.resolve_bootloader_device("/dev/ttyACM0", identity) == "/dev/ttyACM0"


@pytest.mark.parametrize("same_serial", [True, False], ids=["dual-cdc", "two-boards"])
@pytest.mark.parametrize("use_interface", [False, True], ids=["location-suffix", "interface-name"])
def test_legacy_application_reconnect_requires_one_board_at_the_usb_location(
    same_serial: bool, use_interface: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    A legacy bootloader can reconnect through either CDC interface selector only on one board.

    GIVEN: Two ports share a physical USB location and neither has the bootloader serial.
    WHEN: The reconnect resolver falls back to the original USB location.
    THEN: It selects the right CDC interface on one board or refuses ports with conflicting serials.
    """
    mavlink_port = ListPortInfo("COM31")
    mavlink_port.location = "1-4" if use_interface else "1-4:x.0"
    mavlink_port.serial_number = "FC-123"
    mavlink_port.interface = "0"
    console_port = ListPortInfo("COM32")
    console_port.location = "1-4" if use_interface else "1-4:x.2"
    console_port.serial_number = "FC-123" if same_serial else "FC-456"
    console_port.interface = "2"
    monkeypatch.setattr(bl.serial.tools.list_ports, "comports", lambda: [mavlink_port, console_port])
    identity = bl.SerialDeviceIdentity(
        location=mavlink_port.location, serial_number="0", interface="0" if use_interface else ""
    )

    if same_serial:
        assert bl.resolve_bootloader_application_device("COM30", identity, expected_board_id=7000) == "COM31"
    else:
        with pytest.raises(OSError, match="cannot uniquely"):
            bl.resolve_bootloader_application_device("COM30", identity, expected_board_id=7000)


@pytest.mark.parametrize("mavlink_available", [True, False], ids=["both-interfaces", "slcan-only"])
def test_nano7_reconnect_ignores_slcan_at_the_bootloader_interface(
    mavlink_available: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    """
    The Nano7 bootloader interface suffix belongs to SLCAN in running firmware.

    GIVEN: The Nano7 bootloader was on x.2 and the application shares one serial across its two CDC ports.
    WHEN: The application resolver sees SLCAN at x.2, with or without MAVLink at x.0.
    THEN: It selects MAVLink when present and otherwise waits for it to appear.
    """
    mavlink_port = ListPortInfo("COM31")
    mavlink_port.location = "1-4:x.0"
    mavlink_port.serial_number = "FC-123"
    mavlink_port.description = "ArduPilot MAVLink (COM31)"
    slcan_port = ListPortInfo("COM32")
    slcan_port.location = "1-4:x.2"
    slcan_port.serial_number = mavlink_port.serial_number
    slcan_port.description = "ArduPilot SLCAN (COM32)"
    monkeypatch.setattr(
        bl.serial.tools.list_ports, "comports", lambda: [slcan_port, mavlink_port] if mavlink_available else [slcan_port]
    )
    identity = bl.SerialDeviceIdentity(location="1-4:x.2", serial_number="0")

    if mavlink_available:
        assert bl.resolve_bootloader_application_device("COM30", identity, expected_board_id=7000) == "COM31"
    else:
        with pytest.raises(OSError, match="cannot uniquely"):
            bl.resolve_bootloader_application_device("COM30", identity, expected_board_id=7000)


def test_bootloader_port_refuses_identical_macos_dual_cdc_interfaces(monkeypatch: pytest.MonkeyPatch) -> None:
    """Identical CDC metadata must remain fail-closed after reboot."""
    first_port = ListPortInfo("/dev/cu.usbmodem14101")
    first_port.location = "1-2.3"
    first_port.serial_number = "FC-123"
    first_port.interface = "0"
    second_port = ListPortInfo("/dev/cu.usbmodem14102")
    second_port.location = "1-2.3"
    second_port.serial_number = "FC-123"
    second_port.interface = "0"
    monkeypatch.setattr(bl.serial.tools.list_ports, "comports", lambda: [first_port, second_port])

    identity = bl.SerialDeviceIdentity(location="1-2.3", serial_number="FC-123", interface="0")

    with pytest.raises(OSError, match="cannot uniquely"):
        bl.resolve_bootloader_device("/dev/cu.usbmodem14101", identity)


def test_bootloader_port_selects_the_captured_macos_dual_cdc_interface(monkeypatch: pytest.MonkeyPatch) -> None:
    """A captured CDC interface disambiguates the two ports exposed by macOS."""
    mavlink_port = ListPortInfo("/dev/cu.usbmodem14101")
    mavlink_port.location = "1-2.3"
    mavlink_port.serial_number = "FC-123"
    mavlink_port.interface = "0"
    console_port = ListPortInfo("/dev/cu.usbmodem14102")
    console_port.location = "1-2.3"
    console_port.serial_number = "FC-123"
    console_port.interface = "2"
    monkeypatch.setattr(bl.serial.tools.list_ports, "comports", lambda: [mavlink_port, console_port])

    identity = bl.SerialDeviceIdentity(location="1-2.3", serial_number="FC-123", interface="0")

    assert bl.resolve_bootloader_device("/dev/cu.usbmodem14101", identity) == "/dev/cu.usbmodem14101"


def test_bootloader_port_accepts_a_sole_match_when_its_interface_changes(monkeypatch: pytest.MonkeyPatch) -> None:
    """The application interface must not exclude the sole bootloader candidate."""
    port = ListPortInfo("/dev/cu.usbmodem14101")
    port.location = "1-2.3"
    port.serial_number = "FC-123"
    port.interface = "Bootloader"
    monkeypatch.setattr(bl.serial.tools.list_ports, "comports", lambda: [port])

    identity = bl.SerialDeviceIdentity(location="1-2.3", serial_number="FC-123", interface="ArduPilot")

    assert bl.resolve_bootloader_device("/dev/cu.usbmodem14101", identity) == "/dev/cu.usbmodem14101"


def test_bootloader_port_refuses_duplicate_serials_on_different_devices_despite_interface_match(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An interface name must not select one of several physical USB devices."""
    bootloader_port = ListPortInfo("/dev/ttyACM0")
    bootloader_port.serial_number = "DUP"
    bootloader_port.location = "1-2.3"
    bootloader_port.interface = "Bootloader"
    other_port = ListPortInfo("/dev/ttyACM1")
    other_port.serial_number = "DUP"
    other_port.location = "1-2.4"
    other_port.interface = "ArduPilot"
    monkeypatch.setattr(bl.serial.tools.list_ports, "comports", lambda: [bootloader_port, other_port])

    identity = bl.SerialDeviceIdentity(serial_number="DUP", interface="ArduPilot")

    with pytest.raises(OSError, match="cannot uniquely"):
        bl.resolve_bootloader_device("/dev/ttyACM0", identity)


def test_capture_serial_identity_follows_a_symlinked_device_path(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """USB metadata is retained when the selected port is a symlink such as by-id."""
    device = tmp_path / "ttyACM0"
    device.touch()
    device_link = tmp_path / "usb-ArduPilot"
    try:
        device_link.symlink_to(device)
    except OSError as error:
        if sys.platform == "win32" and getattr(error, "winerror", None) == 1314:
            pytest.skip("Windows symlink privilege is unavailable")
        raise
    port = ListPortInfo(str(device))
    port.location = "1-2.3"
    port.serial_number = "FC-123"
    monkeypatch.setattr(bl.serial.tools.list_ports, "comports", lambda: [port])

    assert bl.capture_serial_device_identity(str(device_link)) == bl.SerialDeviceIdentity(
        location="1-2.3", serial_number="FC-123"
    )


def test_capture_serial_identity_preserves_macos_cdc_interface(monkeypatch: pytest.MonkeyPatch) -> None:
    """The selected macOS CDC interface is retained for post-reboot resolution."""
    port = ListPortInfo("/dev/cu.usbmodem14101")
    port.location = "1-2.3"
    port.serial_number = "FC-123"
    port.interface = "0"
    monkeypatch.setattr(bl.serial.tools.list_ports, "comports", lambda: [port])

    assert bl.capture_serial_device_identity(port.device) == bl.SerialDeviceIdentity(
        location="1-2.3", serial_number="FC-123", interface="0"
    )
