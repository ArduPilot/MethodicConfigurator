"""
Capture and resolve USB identities for firmware upload.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2024-2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

from __future__ import annotations

from dataclasses import dataclass, field
from logging import debug as logging_debug
from pathlib import Path
from typing import TYPE_CHECKING

from ardupilot_methodic_configurator import _
from ardupilot_methodic_configurator.backend_flightcontroller_factory_serial import SystemSerialPortDiscovery

if TYPE_CHECKING:
    from collections.abc import Callable, Sequence

    from serial.tools.list_ports_common import ListPortInfo

_system_ports = SystemSerialPortDiscovery().get_available_ports


# The PX4 and MindPX IDs are listed as alternate bootloader IDs by ArduPilot:
# https://github.com/ArduPilot/ardupilot/blob/ed3795bcb8b5fafa3ab88eb1af295391006e04cd/Tools/scripts/generate_manifest.py#L302-L335
_LEGACY_BOOTLOADER_USB_IDS = {
    9: (0x26AC, 0x0011),  # FMUv2/FMUv3
    11: (0x26AC, 0x0012),  # FMUv4
    13: (0x26AC, 0x0013),  # FMUv4 Pro
    50: (0x26AC, 0x0032),  # FMUv5
    53: (0x3185, 0x0035),  # Pixhawk6X
    56: (0x3185, 0x0038),  # Pixhawk6C
    88: (0x26AC, 0x0030),  # MindPX v2
    7000: (0x3163, 0x004C),  # CUAV-7-Nano factory bootloader reports USB serial "0".
}


@dataclass(frozen=True)
class SerialDeviceIdentity:
    """Stable USB attributes which survive a bootloader serial-port rename."""

    location: str = ""
    serial_number: str = ""
    interface: str = ""
    usb_id: tuple[int | None, int | None] = (None, None)

    @property
    def is_stable(self) -> bool:
        """Return whether this snapshot contains a USB location or serial number."""
        return bool(self.location or self.serial_number)


def capture_serial_device_identity(
    device: str, *, enumerate_ports: Callable[[], Sequence[ListPortInfo]] = _system_ports
) -> SerialDeviceIdentity | None:
    """Capture stable USB metadata, requiring a unique serial when there is no location."""
    ports = enumerate_ports()
    matches = [port for port in ports if port.device == device]
    if not matches:
        try:
            resolved_device = Path(device).resolve(strict=True)
        except OSError:
            return None
        matches = [port for port in ports if _serial_port_matches_device(port.device, resolved_device)]
    if len(matches) != 1:
        return None
    port = matches[0]
    identity = SerialDeviceIdentity(
        location=port.location or "",
        serial_number=port.serial_number or "",
        interface=port.interface or "",
        usb_id=(port.vid, port.pid),
    )
    if not identity.location and (
        not identity.serial_number
        or any(other is not port and other.serial_number == identity.serial_number for other in ports)
    ):
        return None
    return identity


def _serial_port_matches_device(port_device: str, resolved_device: Path) -> bool:
    """Return whether a listed serial device resolves to the selected device."""
    try:
        return Path(port_device).resolve(strict=True) == resolved_device
    except OSError:
        return False


def _physical_usb_location(location: object) -> str:
    """Return the USB device location without a platform interface suffix."""
    return str(location or "").split(":", 1)[0]


def _match_usb_device(identity: SerialDeviceIdentity, ports: Sequence[ListPortInfo]) -> str:
    """Resolve the captured USB identity within one enumeration of the available ports."""
    matches = [
        port
        for port in ports
        if all(
            not expected
            or (
                _physical_usb_location(getattr(port, attribute, "")) == _physical_usb_location(expected)
                if attribute == "location"
                else getattr(port, attribute, "") == expected
            )
            for attribute, expected in (
                ("location", identity.location),
                ("serial_number", identity.serial_number),
            )
        )
    ]
    # Prefer the captured, interface-qualified location when application
    # firmware exposes several CDC ports.  The bootloader commonly exposes
    # only one port with a different suffix, so retain physical matches when
    # there is no exact match.
    if len(matches) > 1 and identity.location:
        exact = [port for port in matches if str(getattr(port, "location", "") or "") == identity.location]
        if len(exact) == 1:
            matches = exact
    # An application-port interface identifier need not be reproduced by the
    # bootloader.  It can only disambiguate ports from one identified device;
    # it must never eliminate a sole candidate or select between devices.
    # Linux and Windows typically leave this field unset for ArduPilot CDC ports.
    if len(matches) > 1 and identity.interface:
        locations = {_physical_usb_location(getattr(port, "location", "")) for port in matches}
        if len(locations) == 1 and locations != {""}:
            narrowed = [port for port in matches if str(getattr(port, "interface", "") or "") == identity.interface]
            if len(narrowed) == 1:
                matches = narrowed
    if len(matches) == 1:
        return str(matches[0].device)
    msg = _("cannot uniquely locate the bootloader USB device")
    raise OSError(msg)


def resolve_probed_bootloader_port(identity: SerialDeviceIdentity | None, ports: Sequence[ListPortInfo]) -> str:
    """Find the probed device in the same USB mode; a physical location alone is insufficient."""
    if identity is None or not identity.serial_number:
        msg = _("cannot uniquely locate the bootloader USB device")
        raise OSError(msg)
    vid, pid = identity.usb_id
    candidates = [port for port in ports if (vid is None or port.vid == vid) and (pid is None or port.pid == pid)]
    return _match_usb_device(identity, candidates)


@dataclass(frozen=True)
class FirmwareUsbTarget:
    """Resolve each phase against the USB evidence captured for one upload."""

    device: str
    board_id: int
    _identity: SerialDeviceIdentity | None
    _bootloader_only: bool
    _enumerate_ports: Callable[[], Sequence[ListPortInfo]] = field(repr=False, compare=False)

    @classmethod
    def capture(
        cls,
        device: str,
        board_id: int,
        *,
        bootloader_only: bool,
        connected_identity: SerialDeviceIdentity | None,
        enumerate_ports: Callable[[], Sequence[ListPortInfo]] = _system_ports,
    ) -> FirmwareUsbTarget:
        """Reuse the accepted bootloader identity, or capture the live MAVLink port before reboot."""
        # A bootloader-only retry must never adopt whoever now owns the original port.
        identity = (
            connected_identity if bootloader_only else capture_serial_device_identity(device, enumerate_ports=enumerate_ports)
        )
        return cls(device, board_id, identity, bootloader_only, enumerate_ports)

    @property
    def has_stable_identity(self) -> bool:
        """Return whether the captured target carries USB evidence for upload."""
        identity = self._identity
        return identity is not None and (bool(identity.serial_number) if self._bootloader_only else identity.is_stable)

    def _require_identity(self) -> SerialDeviceIdentity:
        identity = self._identity
        if identity is None or not self.has_stable_identity:
            msg = _("cannot uniquely locate the bootloader USB device")
            raise OSError(msg)
        return identity

    def resolve_bootloader_port(self) -> str:
        """Locate the bootloader, allowing a changed serial only on a known transition from MAVLink."""
        identity = self._require_identity()
        ports = self._enumerate_ports()
        if self._bootloader_only:
            return resolve_probed_bootloader_port(identity, ports)
        try:
            return _match_usb_device(identity, ports)
        except OSError:
            legacy_usb_id = _LEGACY_BOOTLOADER_USB_IDS.get(self.board_id)
            location = _physical_usb_location(identity.location)
            if legacy_usb_id is None or not location or not identity.serial_number:
                raise
            matches = [port for port in ports if _physical_usb_location(getattr(port, "location", "")) == location]
            if len(matches) != 1 or (matches[0].vid, matches[0].pid) != legacy_usb_id:
                raise
            logging_debug("Found legacy bootloader port for board ID %d at the captured USB location", self.board_id)
            return str(matches[0].device)

    def resolve_application_port(self) -> str:
        """Locate the application, allowing a changed serial only for a known bootloader origin."""
        identity = self._require_identity()
        ports = self._enumerate_ports()
        try:
            return _match_usb_device(identity, ports)
        except OSError:
            location = _physical_usb_location(identity.location)
            if (
                not self._bootloader_only
                or self.board_id not in _LEGACY_BOOTLOADER_USB_IDS
                or not location
                or not identity.serial_number
            ):
                raise
            ports_at_location = [port for port in ports if _physical_usb_location(port.location) == location]
            serial_numbers = {port.serial_number for port in ports_at_location if port.serial_number}
            if identity.serial_number in serial_numbers or len(serial_numbers) > 1:
                # An ambiguous strict match must not fall back to a different serial.
                raise
            # A bootloader can reuse the application's SLCAN suffix (e.g. CUAV-7-Nano on Windows).
            application_ports = [
                port for port in ports_at_location if "slcan" not in f"{port.interface} {port.description}".lower()
            ]
            application_identity = SerialDeviceIdentity(location=identity.location, interface=identity.interface)
            reconnect_device = _match_usb_device(application_identity, application_ports)
            logging_debug("Found application port for board ID %d at the captured USB location", self.board_id)
            return reconnect_device
