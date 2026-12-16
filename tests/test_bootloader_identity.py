#!/usr/bin/env python3

"""
Regression tests for firmware USB identity resolution.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

import sys
from collections.abc import Callable, Sequence
from pathlib import Path
from unittest.mock import Mock

import pytest
from serial.tools.list_ports_common import ListPortInfo

from ardupilot_methodic_configurator.backend_flightcontroller_firmware_usb import (
    FirmwareUsbTarget,
    SerialDeviceIdentity,
    capture_serial_device_identity,
)


def _capture_target(
    device: str,
    identity: SerialDeviceIdentity,
    enumerate_ports: Callable[[], Sequence[ListPortInfo]],
    *,
    board_id: int = 1063,
    bootloader_only: bool = False,
) -> FirmwareUsbTarget:
    """Present the selected port at capture, then return the supplied USB snapshots."""
    original = ListPortInfo(device)
    original.location = identity.location
    original.serial_number = identity.serial_number
    original.interface = identity.interface
    original.vid, original.pid = identity.usb_id
    capturing = True
    target = FirmwareUsbTarget.capture(
        device,
        board_id,
        bootloader_only=bootloader_only,
        connected_identity=identity if bootloader_only else None,
        enumerate_ports=lambda: [original] if capturing else enumerate_ports(),
    )
    capturing = False
    return target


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
def test_fmuv5_upload_finds_legacy_bootloader_at_same_usb_location(bootloader_serial: str | None) -> None:
    """
    An FMUv5 legacy bootloader can change its USB serial and COM port.

    GIVEN: Board ID 50 reappears at the captured USB location with PX4 VID/PID 26ac:0032.
    WHEN: Upload discovery resolves the new port.
    THEN: Both matching rules use the same port enumeration and reconnect matching stays strict.
    """
    identity = SerialDeviceIdentity(location="1-3:x.0", serial_number="FC-serial")
    bootloader = _px4_fmuv5_port(serial_number=bootloader_serial)
    enumerate_ports = Mock(return_value=[bootloader])
    target = _capture_target("COM11", identity, enumerate_ports, board_id=50)

    assert target.resolve_bootloader_port() == "COM9"
    enumerate_ports.assert_called_once_with()
    with pytest.raises(OSError, match="cannot uniquely"):
        target.resolve_application_port()

    bootloader_target = _capture_target("COM11", identity, enumerate_ports, board_id=50, bootloader_only=True)
    with pytest.raises(OSError, match="cannot uniquely"):
        bootloader_target.resolve_bootloader_port()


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
    condition: str, bootloader_board: tuple[int, tuple[int, int]]
) -> None:
    """
    A changed USB serial is accepted only with specific, unambiguous hardware evidence.

    GIVEN: The board ID, bootloader USB ID, physical location, or uniqueness check fails.
    WHEN: Upload discovery tries to resolve the bootloader.
    THEN: It refuses to choose a serial port.
    """
    board_id, usb_id = bootloader_board
    identity = SerialDeviceIdentity(location="" if condition == "no-location" else "1-3:x.0", serial_number="FC-serial")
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
    target = _capture_target("COM11", identity, lambda: ports, board_id=9 if condition == "different-board" else board_id)

    with pytest.raises(OSError, match="cannot uniquely"):
        target.resolve_bootloader_port()


def test_bootloader_port_refuses_a_partial_usb_identity_match() -> None:
    """
    A bootloader port must match every captured USB identity attribute.

    GIVEN: A controller was captured with both a USB location and serial number
    WHEN: Only one of those attributes matches a re-enumerated port
    THEN: The stale or different controller is rejected
    """
    port = ListPortInfo("COM11")
    port.location = "1-2.3"
    port.serial_number = "FC-other"
    identity = SerialDeviceIdentity(location="1-2.3", serial_number="FC-123")
    target = _capture_target("COM7", identity, lambda: [port])

    with pytest.raises(OSError, match="cannot uniquely"):
        target.resolve_bootloader_port()


def test_bootloader_port_refuses_an_ambiguous_macos_dual_cdc_match() -> None:
    """An application-port interface identifier cannot safely identify a bootloader port."""
    mavlink_port = ListPortInfo("/dev/cu.usbmodem14101")
    mavlink_port.location = "1-2.3"
    mavlink_port.serial_number = "FC-123"
    mavlink_port.interface = "0"
    console_port = ListPortInfo("/dev/cu.usbmodem14102")
    console_port.location = "1-2.3"
    console_port.serial_number = "FC-123"
    console_port.interface = "2"
    identity = SerialDeviceIdentity(location="1-2.3", serial_number="FC-123")
    target = _capture_target("/dev/cu.usbmodem14101", identity, lambda: [mavlink_port, console_port])

    with pytest.raises(OSError, match="cannot uniquely"):
        target.resolve_bootloader_port()


def test_bootloader_port_matches_linux_interface_qualified_location() -> None:
    """A second Linux CDC interface still maps to the same bootloader device."""
    bootloader_port = ListPortInfo("/dev/ttyACM0")
    bootloader_port.location = "1-2.3:1.0"
    bootloader_port.serial_number = "FC-123"
    bootloader_port.interface = None
    identity = SerialDeviceIdentity(location="1-2.3:1.2", serial_number="FC-123")
    target = _capture_target("/dev/ttyACM1", identity, lambda: [bootloader_port])

    assert target.resolve_bootloader_port() == "/dev/ttyACM0"


def test_application_port_prefers_an_exact_interface_qualified_location() -> None:
    """A dual-CDC application reconnects to the originally selected port."""
    mavlink_port = ListPortInfo("/dev/ttyACM0")
    mavlink_port.location = "1-2.3:1.0"
    mavlink_port.serial_number = "FC-123"
    mavlink_port.interface = None
    console_port = ListPortInfo("/dev/ttyACM1")
    console_port.location = "1-2.3:1.2"
    console_port.serial_number = "FC-123"
    console_port.interface = None
    identity = SerialDeviceIdentity(location="1-2.3:1.0", serial_number="FC-123")
    target = _capture_target("/dev/ttyACM0", identity, lambda: [mavlink_port, console_port])

    assert target.resolve_application_port() == "/dev/ttyACM0"


@pytest.mark.parametrize("same_serial", [True, False], ids=["dual-cdc", "two-boards"])
@pytest.mark.parametrize("use_interface", [False, True], ids=["location-suffix", "interface-name"])
def test_legacy_application_reconnect_requires_one_board_at_the_usb_location(same_serial: bool, use_interface: bool) -> None:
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
    identity = SerialDeviceIdentity(location=mavlink_port.location, serial_number="0", interface="0" if use_interface else "")
    target = _capture_target("COM30", identity, lambda: [mavlink_port, console_port], board_id=7000, bootloader_only=True)

    if same_serial:
        assert target.resolve_application_port() == "COM31"
    else:
        with pytest.raises(OSError, match="cannot uniquely"):
            target.resolve_application_port()


@pytest.mark.parametrize("mavlink_available", [True, False], ids=["both-interfaces", "slcan-only"])
def test_nano7_reconnect_ignores_slcan_at_the_bootloader_interface(mavlink_available: bool) -> None:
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
    ports = [slcan_port, mavlink_port] if mavlink_available else [slcan_port]
    identity = SerialDeviceIdentity(location="1-4:x.2", serial_number="0")
    target = _capture_target("COM30", identity, lambda: ports, board_id=7000, bootloader_only=True)

    if mavlink_available:
        assert target.resolve_application_port() == "COM31"
    else:
        with pytest.raises(OSError, match="cannot uniquely"):
            target.resolve_application_port()


def test_bootloader_port_refuses_identical_macos_dual_cdc_interfaces() -> None:
    """Identical CDC metadata must remain fail-closed after reboot."""
    first_port = ListPortInfo("/dev/cu.usbmodem14101")
    first_port.location = "1-2.3"
    first_port.serial_number = "FC-123"
    first_port.interface = "0"
    second_port = ListPortInfo("/dev/cu.usbmodem14102")
    second_port.location = "1-2.3"
    second_port.serial_number = "FC-123"
    second_port.interface = "0"
    identity = SerialDeviceIdentity(location="1-2.3", serial_number="FC-123", interface="0")
    target = _capture_target("/dev/cu.usbmodem14101", identity, lambda: [first_port, second_port])

    with pytest.raises(OSError, match="cannot uniquely"):
        target.resolve_bootloader_port()


def test_bootloader_port_selects_the_captured_macos_dual_cdc_interface() -> None:
    """A captured CDC interface disambiguates the two ports exposed by macOS."""
    mavlink_port = ListPortInfo("/dev/cu.usbmodem14101")
    mavlink_port.location = "1-2.3"
    mavlink_port.serial_number = "FC-123"
    mavlink_port.interface = "0"
    console_port = ListPortInfo("/dev/cu.usbmodem14102")
    console_port.location = "1-2.3"
    console_port.serial_number = "FC-123"
    console_port.interface = "2"
    identity = SerialDeviceIdentity(location="1-2.3", serial_number="FC-123", interface="0")
    target = _capture_target("/dev/cu.usbmodem14101", identity, lambda: [mavlink_port, console_port])

    assert target.resolve_bootloader_port() == "/dev/cu.usbmodem14101"


def test_bootloader_port_accepts_a_sole_match_when_its_interface_changes() -> None:
    """The application interface must not exclude the sole bootloader candidate."""
    port = ListPortInfo("/dev/cu.usbmodem14101")
    port.location = "1-2.3"
    port.serial_number = "FC-123"
    port.interface = "Bootloader"
    identity = SerialDeviceIdentity(location="1-2.3", serial_number="FC-123", interface="ArduPilot")
    target = _capture_target("/dev/cu.usbmodem14101", identity, lambda: [port])

    assert target.resolve_bootloader_port() == "/dev/cu.usbmodem14101"


def test_bootloader_port_refuses_duplicate_serials_on_different_devices_despite_interface_match() -> None:
    """An interface name must not select one of several physical USB devices."""
    bootloader_port = ListPortInfo("/dev/ttyACM0")
    bootloader_port.serial_number = "DUP"
    bootloader_port.location = "1-2.3"
    bootloader_port.interface = "Bootloader"
    other_port = ListPortInfo("/dev/ttyACM1")
    other_port.serial_number = "DUP"
    other_port.location = "1-2.4"
    other_port.interface = "ArduPilot"
    identity = SerialDeviceIdentity(serial_number="DUP", interface="ArduPilot")
    target = _capture_target("/dev/ttyACM0", identity, lambda: [bootloader_port, other_port])

    with pytest.raises(OSError, match="cannot uniquely"):
        target.resolve_bootloader_port()


def test_capture_serial_identity_follows_a_symlinked_device_path(tmp_path: Path) -> None:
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

    assert capture_serial_device_identity(str(device_link), enumerate_ports=lambda: [port]) == SerialDeviceIdentity(
        location="1-2.3", serial_number="FC-123"
    )


def test_capture_serial_identity_preserves_macos_cdc_interface() -> None:
    """The selected macOS CDC interface is retained for post-reboot resolution."""
    port = ListPortInfo("/dev/cu.usbmodem14101")
    port.location = "1-2.3"
    port.serial_number = "FC-123"
    port.interface = "0"

    assert capture_serial_device_identity(port.device, enumerate_ports=lambda: [port]) == SerialDeviceIdentity(
        location="1-2.3", serial_number="FC-123", interface="0"
    )


def test_serial_identity_capture_and_resolution_require_a_unique_device() -> None:
    """
    Capture USB metadata and resolve against fresh snapshots.

    GIVEN: A port with stable USB attributes, followed by its absence.
    WHEN: The target captures identity and later looks for its bootloader.
    THEN: It opens the matching port only while the evidence is available.
    """
    port = ListPortInfo("COM7")
    port.location = "1-2.3:1.0"
    port.serial_number = "ABC123"
    port.interface = "0"
    ports = [port]

    assert capture_serial_device_identity("COM7", enumerate_ports=lambda: ports) == SerialDeviceIdentity(
        "1-2.3:1.0", "ABC123", "0"
    )
    target = FirmwareUsbTarget.capture(
        "COM7", 9, bootloader_only=False, connected_identity=None, enumerate_ports=lambda: ports
    )
    assert target.has_stable_identity
    assert target.resolve_bootloader_port() == "COM7"

    ports.clear()
    assert capture_serial_device_identity("COM7", enumerate_ports=lambda: ports) is None
    with pytest.raises(OSError, match="cannot uniquely locate"):
        target.resolve_bootloader_port()


def test_bootloader_port_is_re_resolved_by_usb_identity_and_ambiguity_is_refused() -> None:
    """A re-enumerated bootloader must not reuse an arbitrary stale serial port."""
    reenumerated = ListPortInfo("COM11")
    reenumerated.location = "1-2.3"
    reenumerated.serial_number = "FC-123"
    ports = [reenumerated]

    identity = SerialDeviceIdentity(location="1-2.3", serial_number="FC-123")
    target = _capture_target("COM7", identity, lambda: ports)
    assert target.resolve_bootloader_port() == "COM11"

    duplicate = ListPortInfo("COM12")
    duplicate.location = "1-2.3"
    duplicate.serial_number = "FC-123"
    ports.append(duplicate)
    with pytest.raises(OSError, match="cannot uniquely"):
        target.resolve_bootloader_port()


def test_usb_identity_is_used_for_reenumerated_linux_devices() -> None:
    """A matching USB identity must win over the old Linux device path."""
    reenumerated = ListPortInfo("/dev/ttyACM1")
    reenumerated.location = "1-2.3"
    reenumerated.serial_number = "FC-123"

    identity = SerialDeviceIdentity(location="1-2.3", serial_number="FC-123")
    target = _capture_target("/dev/ttyACM0", identity, lambda: [reenumerated])

    assert target.resolve_bootloader_port() == "/dev/ttyACM1"


def test_bootloader_port_prefers_usb_identity_over_reused_linux_device_path() -> None:
    """A newly assigned tty path must not override the captured controller identity."""
    reenumerated = ListPortInfo("/dev/ttyACM1")
    reenumerated.location = "1-2.3"
    reenumerated.serial_number = "FC-123"
    replacement = ListPortInfo("/dev/ttyACM0")
    replacement.location = "1-2.4"
    replacement.serial_number = "OTHER"
    identity = SerialDeviceIdentity(location="1-2.3", serial_number="FC-123")
    target = _capture_target(replacement.device, identity, lambda: [replacement, reenumerated])

    assert target.resolve_bootloader_port() == reenumerated.device


@pytest.mark.parametrize(
    "identity",
    [None, SerialDeviceIdentity(), SerialDeviceIdentity(location="1-3:x.0")],
    ids=["absent", "empty", "location-only"],
)
def test_bootloader_upload_requires_usb_metadata(identity: SerialDeviceIdentity | None) -> None:
    """The firmware upload target rejects missing metadata instead of trusting the old path."""
    enumerate_ports = Mock(side_effect=AssertionError("must not enumerate an unidentified bootloader"))
    target = FirmwareUsbTarget.capture(
        "COM7", 9, bootloader_only=True, connected_identity=identity, enumerate_ports=enumerate_ports
    )

    assert not target.has_stable_identity
    with pytest.raises(OSError, match="cannot uniquely locate"):
        target.resolve_bootloader_port()
    with pytest.raises(OSError, match="cannot uniquely locate"):
        target.resolve_application_port()


def test_bootloader_serial_alone_works_only_while_unique() -> None:
    """
    A reported USB serial can identify a bootloader even when location is unavailable.

    GIVEN: A bootloader with a unique serial and no USB location.
    WHEN: Its port changes, then another device reports the same serial.
    THEN: Resolution follows the bootloader until the serial becomes ambiguous.
    """
    original = ListPortInfo("COM7")
    original.serial_number = "FC-123"
    ports = [original]
    identity = capture_serial_device_identity(original.device, enumerate_ports=lambda: ports)
    assert identity == SerialDeviceIdentity(serial_number="FC-123")
    target = FirmwareUsbTarget.capture(
        original.device, 9, bootloader_only=True, connected_identity=identity, enumerate_ports=lambda: ports
    )

    renamed = ListPortInfo("COM11")
    renamed.serial_number = original.serial_number
    ports[:] = [renamed]
    assert target.resolve_bootloader_port() == "COM11"

    duplicate = ListPortInfo("COM12")
    duplicate.serial_number = original.serial_number
    ports.append(duplicate)
    with pytest.raises(OSError, match="cannot uniquely locate"):
        target.resolve_bootloader_port()
    assert capture_serial_device_identity(renamed.device, enumerate_ports=lambda: ports) is None


@pytest.mark.parametrize("usb_id", [(0x26AC, 0x0033), (0x3185, 0x0032)], ids=["different-product", "different-vendor"])
def test_probed_bootloader_requires_same_usb_ids(usb_id: tuple[int, int]) -> None:
    """
    An upload bound to a bootloader also checks the captured USB vendor and product.

    GIVEN: An FMUv5 bootloader connected with a known USB serial, location and VID/PID.
    WHEN: A port at that location reports the serial but a different USB vendor or product.
    THEN: The uploader cannot reopen it as the probed bootloader.
    """
    original = _px4_fmuv5_port(serial_number="PX4-serial")
    ports = [original]
    identity = capture_serial_device_identity(original.device, enumerate_ports=lambda: ports)
    assert identity is not None
    assert identity.usb_id == (original.vid, original.pid)
    target = FirmwareUsbTarget.capture(
        original.device, 50, bootloader_only=True, connected_identity=identity, enumerate_ports=lambda: ports
    )
    assert target.resolve_bootloader_port() == original.device

    replacement = _px4_fmuv5_port(serial_number="PX4-serial")
    replacement.vid, replacement.pid = usb_id
    ports[:] = [replacement]

    with pytest.raises(OSError, match="cannot uniquely locate"):
        target.resolve_bootloader_port()


def test_bootloader_port_refuses_a_different_usb_serial() -> None:
    """A different USB serial number cannot satisfy the captured identity."""
    replacement = ListPortInfo("/dev/ttyACM1")
    replacement.location = "1-2.3"
    replacement.serial_number = "OTHER"
    identity = SerialDeviceIdentity(location="1-2.3", serial_number="ORIGINAL")
    target = _capture_target("/dev/ttyACM0", identity, lambda: [replacement])

    with pytest.raises(OSError, match="cannot uniquely"):
        target.resolve_bootloader_port()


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
    identity = SerialDeviceIdentity(location=location, serial_number="original")
    bootloader_only, board_id = initial_link
    target = _capture_target("COM9", identity, lambda: ports, board_id=board_id, bootloader_only=bootloader_only)

    if expected is None:
        with pytest.raises(OSError, match="cannot uniquely locate"):
            target.resolve_application_port()
    else:
        assert target.resolve_application_port() == expected
