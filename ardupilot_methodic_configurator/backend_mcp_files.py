"""
Handle local files for MCP transfers and log analysis.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

import os
from collections.abc import Callable, Generator
from contextlib import contextmanager, suppress
from pathlib import Path
from shutil import copyfileobj
from stat import S_ISREG
from tempfile import NamedTemporaryFile, TemporaryDirectory

from ardupilot_methodic_configurator.data_model_mcp_dto import McpErrorCode, McpRequestError
from ardupilot_methodic_configurator.log_analysis.backend_data_sources import load_apm_pdef
from ardupilot_methodic_configurator.log_analysis.utils import APMDoc


def require_file(path: Path, missing_message: str = "Local file is missing.") -> os.stat_result:
    """Return a single snapshot of a regular file for transfer or analysis."""
    try:
        info = path.stat()
    except (FileNotFoundError, NotADirectoryError) as exc:
        raise McpRequestError(McpErrorCode.FILE_NOT_FOUND, missing_message) from exc
    if not S_ISREG(info.st_mode):
        raise McpRequestError(McpErrorCode.FILE_NOT_FOUND, missing_message)
    return info


def check_analyzed_log(path: Path, previous: os.stat_result) -> None:
    """Reject cached outcomes after a log has been removed, replaced or modified."""
    current = require_file(path, "The analyzed log no longer exists.")
    if not os.path.samestat(current, previous) or (current.st_mtime_ns, current.st_size) != (
        previous.st_mtime_ns,
        previous.st_size,
    ):
        raise McpRequestError(McpErrorCode.LOG_ANALYSIS_FAILED, "Log changed; analyze it again.")


def load_log_metadata(vehicle_dir: str, vehicle_type: str, firmware_version: str) -> APMDoc | None:
    """Fetch metadata for a mismatched log without reading or overwriting project metadata."""
    with TemporaryDirectory(dir=vehicle_dir or None) as temp_dir:
        return load_apm_pdef(temp_dir, vehicle_type, firmware_version, use_current_directory_cache=False)


def download_destination(path: Path, *, overwrite: bool) -> os.stat_result | None:
    """Snapshot an existing regular file before requesting permission to replace it."""
    try:
        existing = path.lstat()
    except FileNotFoundError:
        return None
    if not overwrite or not S_ISREG(existing.st_mode):
        raise McpRequestError(McpErrorCode.PATH_NOT_ALLOWED, "Destination already exists.")
    return existing


@contextmanager
def staged_download(directory: Path) -> Generator[Path]:
    """Stage in the destination directory so publication stays on the same filesystem."""
    directory.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(dir=directory, delete=False) as temp:
        path = Path(temp.name)
    try:
        yield path
    finally:
        path.unlink(missing_ok=True)


@contextmanager
def new_flight_log(directory: Path) -> Generator[Path]:
    """Reserve a unique log filename and discard it if the transfer fails or is cancelled."""
    directory.mkdir(parents=True, exist_ok=True)
    with NamedTemporaryFile(prefix="flight-", suffix=".bin", dir=directory, delete=False) as temp:
        path = Path(temp.name)
    try:
        yield path
    except BaseException:
        path.unlink(missing_ok=True)
        raise


def publish_download(
    source: Path, destination: Path, *, existing: os.stat_result | None, check_request: Callable[[], None]
) -> int:
    """Publish a verified transfer and return its size, protecting concurrent local changes."""
    size = source.stat().st_size
    check_request()
    if existing is None:
        _publish_new_download(source, destination, check_request)
    else:
        _replace_approved_download(source, destination, existing)
    return size


def _replace_approved_download(source: Path, destination: Path, existing: os.stat_result) -> None:
    """Check that the file is still the one the user approved replacing."""
    try:
        current = destination.lstat()
    except FileNotFoundError as exc:
        raise McpRequestError(McpErrorCode.PATH_NOT_ALLOWED, "The approved destination no longer exists.") from exc
    if not os.path.samestat(existing, current) or (existing.st_size, existing.st_mtime_ns, existing.st_ctime_ns) != (
        current.st_size,
        current.st_mtime_ns,
        current.st_ctime_ns,
    ):
        raise McpRequestError(McpErrorCode.PATH_NOT_ALLOWED, "The approved destination changed during the download.")
    source.replace(destination)


def _publish_new_download(source: Path, destination: Path, check_request: Callable[[], None]) -> None:
    """Publish the verified download without overwriting a file created during transfer."""
    try:
        os.link(source, destination)
    except FileExistsError:
        raise
    except OSError:
        # Some filesystems (including exFAT) support exclusive creation but lack hard links.
        with source.open("rb") as downloaded:
            descriptor = os.open(destination, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            created = None
            try:
                with os.fdopen(descriptor, "wb") as output:
                    created = os.fstat(output.fileno())
                    copyfileobj(downloaded, output)
                check_request()
            except BaseException:
                # Windows requires closing the output before unlinking it.
                with suppress(OSError):
                    if created is not None and os.path.samestat(created, destination.lstat()):
                        destination.unlink(missing_ok=True)
                raise
