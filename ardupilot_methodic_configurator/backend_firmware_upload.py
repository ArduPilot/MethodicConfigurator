"""
Firmware catalog and upload workflow, independent of the Tk frontend.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2024-2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

import gzip
import hashlib
import json
import re
import tempfile
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass
from logging import debug as logging_debug
from logging import error as logging_error
from pathlib import Path
from typing import TYPE_CHECKING
from urllib.parse import urlparse
from urllib.request import getproxies

import httpx2

from ardupilot_methodic_configurator import _
from ardupilot_methodic_configurator.backend_flightcontroller import FlightController
from ardupilot_methodic_configurator.backend_flightcontroller_bootloader import (
    CancellationRequested,
    ConfirmationRequested,
    ProgressCallback,
    load_apj,
)
from ardupilot_methodic_configurator.backend_flightcontroller_connection import _connection_device_key
from ardupilot_methodic_configurator.backend_flightcontroller_firmware_usb import resolve_probed_bootloader_port
from ardupilot_methodic_configurator.backend_internet import log_stale_ssl_cert_file_on_error
from ardupilot_methodic_configurator.data_model_firmware_catalog import FirmwareRelease, releases_for_board
from ardupilot_methodic_configurator.data_model_firmware_upload import (
    BootloaderInfo,
    FirmwareCompatibilityError,
    FirmwareConfirmationError,
    FirmwareConnectionError,
    FirmwareUploadCancelledError,
    parse_apj_board_id,
)

if TYPE_CHECKING:
    from ardupilot_methodic_configurator.backend_flightcontroller_firmware_usb import SerialDeviceIdentity

MANIFEST_URL = "https://firmware.ardupilot.org/manifest.json.gz"
MAX_MANIFEST_DOWNLOAD = 32 * 1024 * 1024
MAX_APJ_DOWNLOAD = 100 * 1024 * 1024


@dataclass(frozen=True)
class FirmwareBoardInfo:
    """Board identity and recommended firmware type for display and selection."""

    board_id: int
    board_name: str
    device: str
    recommended_vehicle_type: str
    bootloader_identity: "SerialDeviceIdentity | None" = None


@dataclass(frozen=True)
class FirmwareUploadCallbacks:
    """Optional callbacks used to report and confirm an upload."""

    cancellation_requested: CancellationRequested | None = None
    confirmation_requested: ConfirmationRequested | None = None
    progress_callback: ProgressCallback | None = None
    status_callback: Callable[[str], None] | None = None


def _ensure_official_https_url(url: str, description: str) -> None:
    """Reject redirects away from the official HTTPS firmware server."""
    parsed = urlparse(url)
    if parsed.hostname != "firmware.ardupilot.org" or parsed.scheme != "https":
        msg = _("The {description} redirected away from the official ArduPilot server").format(description=description)
        raise ValueError(msg)


@contextmanager
def _firmware_download_errors(url: str) -> Generator[None]:
    """Explain proxy failures while retaining the missing-CA-bundle diagnostic."""
    try:
        with log_stale_ssl_cert_file_on_error():
            yield
    except httpx2.ProxyError as exc:
        msg = _(
            "The configured network proxy could not connect to {url}.\n\n"
            "Check your proxy settings and authentication. If this URL works in a browser, "
            "the browser may use a different proxy or automatic proxy configuration. "
            "Ask your network administrator for the correct HTTPS proxy settings and access "
            "to firmware.ardupilot.org on port 443.\n\n"
            "Proxy error: {error}"
        ).format(url=url, error=exc)
        logging_error("%s", msg)
        raise httpx2.ProxyError(msg) from exc
    except (httpx2.ConnectError, httpx2.ConnectTimeout) as exc:
        # Connection failures can also occur for direct connections. Let HTTPX decide
        # whether to bypass the proxy and make the troubleshooting advice conditional.
        request_url = exc.request.url
        proxies = getproxies()
        if not (proxies.get(request_url.scheme) or proxies.get("all")):
            raise
        msg = _(
            "Could not connect to {url}: {error}\n\n"
            "If this request uses a proxy, check HTTPS_PROXY, ALL_PROXY, "
            "and your system proxy settings. If this URL works in a browser, the browser may "
            "use a different proxy or automatic proxy configuration."
        ).format(url=url, error=exc)
        logging_error("%s", msg)
        raise type(exc)(msg, request=exc.request) from exc


def fetch_firmware_manifest() -> dict:
    """Download and decode the official firmware manifest."""
    with (
        _firmware_download_errors(MANIFEST_URL),
        httpx2.stream("GET", MANIFEST_URL, timeout=httpx2.Timeout(90, connect=10), follow_redirects=True) as response,
    ):
        response.raise_for_status()
        _ensure_official_https_url(str(response.url), _("firmware catalog"))
        chunks: list[bytes] = []
        size = 0
        for chunk in response.iter_bytes(65536):
            size += len(chunk)
            if size > MAX_MANIFEST_DOWNLOAD:
                msg = _("The ArduPilot firmware catalog is too large")
                raise ValueError(msg)
            chunks.append(chunk)
    manifest = json.loads(gzip.decompress(b"".join(chunks)))
    if not isinstance(manifest, dict):
        msg = _("The ArduPilot firmware catalog is invalid")
        raise ValueError(msg)
    return manifest


def download_firmware(
    release: FirmwareRelease, destination: Path, cancellation_requested: CancellationRequested | None = None
) -> str:
    """Download one APJ to a temporary file and return its exact SHA-256."""
    digest = hashlib.sha256()
    size = 0
    if cancellation_requested is not None and cancellation_requested():
        msg = _("Firmware download cancelled")
        raise FirmwareUploadCancelledError(msg)
    with (
        _firmware_download_errors(release.url),
        httpx2.stream("GET", release.url, timeout=httpx2.Timeout(90, connect=10), follow_redirects=True) as response,
    ):
        response.raise_for_status()
        _ensure_official_https_url(str(response.url), _("firmware download"))
        temporary_path: Path | None = None
        try:
            with tempfile.NamedTemporaryFile(
                dir=destination.parent, prefix=f".{destination.name}.", suffix=".tmp", delete=False
            ) as output:
                temporary_path = Path(output.name)
                for chunk in response.iter_bytes(65536):
                    if cancellation_requested is not None and cancellation_requested():
                        msg = _("Firmware download cancelled")
                        raise FirmwareUploadCancelledError(msg)
                    size += len(chunk)
                    if size > MAX_APJ_DOWNLOAD:
                        msg = _("The firmware image is too large")
                        raise ValueError(msg)
                    output.write(chunk)
                    digest.update(chunk)
            if not size:
                msg = _("The firmware download is empty")
                raise ValueError(msg)
            temporary_path.replace(destination)
        finally:
            if temporary_path is not None:
                temporary_path.unlink(missing_ok=True)
    return digest.hexdigest()


class FirmwareUploadService:
    """Run catalog and flash operations without any GUI dependencies."""

    @staticmethod
    def disconnect_if_serial_port_removed(flight_controller: FlightController) -> bool:
        """Release a stale serial connection without consuming MAVLink messages."""
        if not flight_controller.can_flash_firmware:
            return False
        try:
            ports = flight_controller.get_serial_ports()
        except OSError as exc:
            logging_debug("Could not check firmware upload connection: %s", exc)
            return False
        identity = flight_controller.bootloader_device_identity
        if identity is not None:
            try:
                resolve_probed_bootloader_port(identity, ports)
            except OSError as exc:
                logging_debug("Bootloader connection is no longer identifiable: %s", exc)
            else:
                return False
        else:
            try:
                # Unresolved filesystem aliases cannot establish that a board was removed.
                connected_device = _connection_device_key(flight_controller.comport_device, raise_on_resolution_error=True)
                available_devices = {_connection_device_key(port.device, raise_on_resolution_error=True) for port in ports}
            except OSError as exc:
                logging_debug("Could not check firmware upload connection: %s", exc)
                return False
            if connected_device in available_devices:
                return False
        flight_controller.disconnect()
        return True

    @staticmethod
    def connected_board_info(flight_controller: FlightController) -> FirmwareBoardInfo | None:
        """Return the connected board identity, or None when it is unavailable."""
        if not flight_controller.has_firmware_link:
            return None
        board_id = parse_apj_board_id(flight_controller.info.apj_board_id)
        if board_id is None:
            return None
        recommended_type = {
            "ArduCopter": "Copter",
            "ArduPlane": "Plane",
            "ArduSub": "Sub",
            "ArduBlimp": "Blimp",
        }.get(flight_controller.info.vehicle_type, flight_controller.info.vehicle_type)
        return FirmwareBoardInfo(
            board_id=board_id,
            board_name=flight_controller.info.firmware_type,
            device=flight_controller.comport_device,
            recommended_vehicle_type=recommended_type,
            bootloader_identity=flight_controller.bootloader_device_identity,
        )

    @staticmethod
    def releases_for_connected_board(board_id: int) -> list[FirmwareRelease]:
        """Return official APJ releases for a board from the current manifest."""
        return releases_for_board(fetch_firmware_manifest(), board_id)

    @staticmethod
    def _board_ready_for_upload(flight_controller: FlightController, callbacks: FirmwareUploadCallbacks) -> FirmwareBoardInfo:
        """Require a directly connected board and an explicit flash confirmation callback."""
        if not flight_controller.can_flash_firmware:
            msg = _("Firmware upload requires a direct USB serial connection to the flight controller")
            raise FirmwareConnectionError(msg)
        if callbacks.confirmation_requested is None:
            msg = _("Firmware upload requires explicit confirmation")
            raise FirmwareConfirmationError(msg)
        board_info = FirmwareUploadService.connected_board_info(flight_controller)
        if board_info is None:
            msg = _("Firmware upload requires the connected flight-controller board ID")
            raise FirmwareConnectionError(msg)
        if board_info.bootloader_identity is not None:
            try:
                resolve_probed_bootloader_port(board_info.bootloader_identity, flight_controller.get_serial_ports())
            except OSError as exc:
                msg = _(
                    "The detected bootloader connection changed. Reconnect the flight controller before uploading firmware."
                )
                raise FirmwareConnectionError(msg) from exc
        return board_info

    @staticmethod
    def upload_release(
        flight_controller: FlightController,
        release: FirmwareRelease,
        *,
        callbacks: FirmwareUploadCallbacks | None = None,
    ) -> BootloaderInfo:
        """Download, validate, flash, verify and reconnect the selected release."""
        callbacks = callbacks or FirmwareUploadCallbacks()
        board_info = FirmwareUploadService._board_ready_for_upload(flight_controller, callbacks)
        if board_info.board_id != release.board_id:
            msg = _("The selected release does not match the connected flight-controller board")
            raise FirmwareCompatibilityError(msg)

        with tempfile.TemporaryDirectory(prefix="ardupilot_firmware_") as directory:
            apj_path = Path(directory) / "firmware.apj"
            if callbacks.status_callback is not None:
                callbacks.status_callback(_("Downloading firmware…"))
            digest = download_firmware(release, apj_path, callbacks.cancellation_requested)
            current_board_info = FirmwareUploadService._board_ready_for_upload(flight_controller, callbacks)
            if (current_board_info.device, current_board_info.board_id, current_board_info.bootloader_identity) != (
                board_info.device,
                board_info.board_id,
                board_info.bootloader_identity,
            ):
                msg = _("The flight-controller connection changed while downloading firmware")
                raise FirmwareConnectionError(msg)
            image = load_apj(apj_path)
            if image.metadata.board_id != release.board_id:
                msg = _("The downloaded firmware does not match the detected board ID")
                raise FirmwareCompatibilityError(msg)
            if release.git_sha:
                expected = release.git_sha.casefold()
                actual = image.metadata.git_identity.casefold()
                if re.fullmatch(r"[0-9a-f]{7,40}", actual) is None or not expected.startswith(actual):
                    msg = _("The downloaded firmware build does not match the selected release")
                    raise FirmwareCompatibilityError(msg)
            return flight_controller.upload_apj_firmware(
                apj_path,
                expected_firmware_sha256=digest,
                expected_bootloader_identity=board_info.bootloader_identity,
                cancellation_requested=callbacks.cancellation_requested,
                confirmation_requested=callbacks.confirmation_requested,
                progress_callback=callbacks.progress_callback,
            )

    @staticmethod
    def upload_custom_file(
        flight_controller: FlightController,
        path: Path,
        *,
        callbacks: FirmwareUploadCallbacks | None = None,
    ) -> BootloaderInfo:
        """Validate and flash a user-selected APJ through the existing upload facade."""
        callbacks = callbacks or FirmwareUploadCallbacks()
        board_info = FirmwareUploadService._board_ready_for_upload(flight_controller, callbacks)
        if callbacks.status_callback is not None:
            callbacks.status_callback(_("Inspecting selected firmware…"))
        image = load_apj(path)
        if image.metadata.board_id != board_info.board_id:
            msg = _("The selected APJ does not match the connected flight-controller board ID")
            raise FirmwareCompatibilityError(msg)
        return flight_controller.upload_apj_firmware(
            path,
            expected_firmware_sha256=image.metadata.apj_sha256,
            expected_bootloader_identity=board_info.bootloader_identity,
            cancellation_requested=callbacks.cancellation_requested,
            confirmation_requested=callbacks.confirmation_requested,
            progress_callback=callbacks.progress_callback,
        )
