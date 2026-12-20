"""
Flight controller file operations using MAVFTP.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2024-2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

import os
import posixpath
from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import dataclass
from enum import Enum, auto
from logging import debug as logging_debug
from logging import error as logging_error
from logging import info as logging_info
from logging import warning as logging_warning
from tempfile import TemporaryDirectory
from threading import RLock
from time import monotonic
from typing import TYPE_CHECKING, ClassVar, Optional, cast

from ardupilot_methodic_configurator import _
from ardupilot_methodic_configurator.backend_flightcontroller_factory_mavftp import create_mavftp_safe
from ardupilot_methodic_configurator.backend_flightcontroller_protocols import (
    FileUploadCheckStatus,
    FileUploadResult,
)
from ardupilot_methodic_configurator.backend_mavftp import FtpError
from ardupilot_methodic_configurator.data_model_flightcontroller_info import FlightControllerInfo, autopilot_request_target

if TYPE_CHECKING:
    from pathlib import Path

    from ardupilot_methodic_configurator.backend_flightcontroller_protocols import (
        FlightControllerConnectionProtocol,
        MavlinkConnection,
    )
    from ardupilot_methodic_configurator.backend_mavftp import MAVFTP, DirectoryEntry

# pylint: disable=too-many-lines


WINDOWS_RESERVED_ENTRY_NAMES = frozenset(
    {
        "CON",
        "PRN",
        "AUX",
        "NUL",
        *(f"COM{index}" for index in range(1, 10)),
        *(f"LPT{index}" for index in range(1, 10)),
    }
)


@dataclass(frozen=True)
class FlightControllerLogFile:
    """A regular file exposed by a flight-controller directory listing."""

    name: str
    remote_path: str
    size_bytes: int
    is_directory: bool = False
    modified_at: int | None = None


class LastLogDownloadResult(Enum):
    """Outcome of attempting to download the most recent flight log."""

    SUCCESS = auto()
    NO_LOGS = auto()
    FAILED = auto()


class LoadedStepFiles:  # pylint: disable=too-few-public-methods
    """Match cached step names (even if missing) and aliases of existing files."""

    def __init__(self, paths: tuple["Path", ...]) -> None:
        self.paths = {path.resolve() for path in paths}
        self.identities = {self._identity(path) for path in self.paths}

    @staticmethod
    def _identity(path: "Path") -> tuple[int, int] | None:
        try:
            info = path.stat()
        except FileNotFoundError:
            return None
        return info.st_dev, info.st_ino

    def contains(self, target: "Path") -> bool:
        """Compare device and inode without calling stat on every step for each target."""
        if target.resolve() in self.paths:
            return True
        identity = self._identity(target)
        return identity is not None and identity in self.identities


def is_safe_local_entry_name(name: str) -> bool:
    """Return whether a remote basename is safe on every supported local OS."""
    windows_stem = name.split(".", maxsplit=1)[0].rstrip(" ").upper()
    return (
        bool(name)
        and name not in {".", ".."}
        and name == name.rstrip(" .")
        and "/" not in name
        and "\\" not in name
        and not any(ord(character) < 32 for character in name)
        and not any(character in name for character in '<>:"|?*')
        and windows_stem not in WINDOWS_RESERVED_ENTRY_NAMES
    )


def is_safe_remote_entry_name(name: str) -> bool:
    """Return whether a name is one unambiguous MAVFTP path component."""
    return (
        isinstance(name, str)
        and bool(name)
        and name not in {".", ".."}
        and "/" not in name
        and "\\" not in name
        and ":" not in name
        and name.isascii()
        and "\0" not in name
    )


def normalize_remote_path(remote_path: str, *, directory: bool = False) -> str:
    """Normalize and validate an absolute MAVFTP path."""
    if not isinstance(remote_path, str) or not remote_path.strip():
        raise ValueError(_("Remote path must not be empty"))

    # Do not strip filename whitespace; only whitespace-only paths are invalid.
    path = remote_path.replace("\\", "/")
    if not path.startswith("/"):
        raise ValueError(_("Remote path must be absolute"))
    if ".." in path.split("/"):
        raise ValueError(_("Remote path must not contain parent-directory segments"))

    normalized = posixpath.normpath(path)
    if not normalized.startswith("/"):
        raise ValueError(_("Remote path must be absolute"))
    normalized = f"/{normalized.lstrip('/')}"
    if any(not is_safe_remote_entry_name(part) for part in normalized.split("/") if part):
        raise ValueError(_("Remote path contains an invalid name"))

    if directory:
        return normalized if normalized == "/" else f"{normalized}/"
    return normalized


class FlightControllerFiles:
    """Serialize file operations and reject callback re-entry without disturbing the active transfer."""

    # MAVFTP timeout constants
    MAVFTP_FILE_OPERATION_TIMEOUT: ClassVar[int] = 10
    MAVFTP_FILE_OPERATION_TIMEOUT_SHORT: ClassVar[int] = 5
    MAVFTP_LOG_SCAN_BUDGET_SECONDS: ClassVar[int] = 15
    MAVFTP_UPLOAD_TIMEOUT_BASE: ClassVar[int] = 30
    MAVFTP_UPLOAD_TIMEOUT_PER_KIB: ClassVar[float] = 0.1
    REMOTE_DIRECTORY_CHECK_ATTEMPTS: ClassVar[int] = 2
    DEFAULT_LOG_DIRECTORY: ClassVar[str] = "/APM/LOGS/"

    def __init__(
        self,
        connection_manager: Optional["FlightControllerConnectionProtocol"] = None,
    ) -> None:
        """
        Initialize the file operations manager.

        Args:
            connection_manager: Connection manager to get master and info from

        """
        if connection_manager is None:
            msg = "connection_manager is required"
            raise ValueError(msg)
        self._connection_manager: FlightControllerConnectionProtocol = connection_manager
        self._mavftp_lock = RLock()
        self._mavftp_operation_active = False
        self._verified_remote_directories: set[str] = set()
        self._directory_cache_session: tuple[MavlinkConnection, tuple[int, int]] | None = None

    @property
    def master(self) -> Optional["MavlinkConnection"]:
        """Get master connection."""
        return self._connection_manager.master

    @property
    def info(self) -> FlightControllerInfo:
        """Get flight controller info."""
        return self._connection_manager.info

    def _create_mavftp_session(self) -> "MAVFTP | None":
        """Open a session and keep directory checks tied to its controller."""
        master = self.master
        if master is None:
            return None
        target = autopilot_request_target(self.info, master)
        if (master, target) != self._directory_cache_session:
            self._verified_remote_directories.clear()
            self._directory_cache_session = (master, target)
        return create_mavftp_safe(master, target=target)

    @contextmanager
    def _mavftp_operation(self) -> Generator[None, None, None]:
        """Serialize threads and reject callback re-entry before a client can reset sessions."""
        with self._mavftp_lock:
            if self._mavftp_operation_active:
                msg = _("Another file operation is already in progress.")
                raise RuntimeError(msg)
            self._mavftp_operation_active = True
            try:
                yield
            finally:
                self._mavftp_operation_active = False

    def upload_file(
        self, local_filename: str, remote_filename: str, progress_callback: Callable[[int, int], None] | None = None
    ) -> bool:
        """Upload a file, reporting acknowledged bytes and total bytes."""
        with self._mavftp_operation():
            return self._upload_file(local_filename, remote_filename, progress_callback)

    # pylint: disable=too-many-return-statements
    def _upload_file(  # noqa: PLR0911
        self, local_filename: str, remote_filename: str, progress_callback: Callable[[int, int], None] | None = None
    ) -> bool:
        """
        Upload a file to the flight controller.

        Args:
            local_filename: Local file path to upload
            remote_filename: Remote file path on flight controller
            progress_callback: Optional callback function for progress updates (current, total)

        Returns:
            bool: True if upload was successful, False otherwise

        """
        if self.master is None:
            logging_error(_("No flight controller connection available for file upload"))
            return False

        try:
            # MAVFTP also accepts virtual files such as @SYS/test.param. Validate
            # those through the same absolute-path normalizer without changing
            # the namespace syntax passed to MAVFTP.
            if isinstance(remote_filename, str) and remote_filename.replace("\\", "/").startswith("@"):
                virtual_filename = remote_filename.replace("\\", "/")
                remote_filename = self._normalize_remote_path(f"/{virtual_filename}").lstrip("/")
            else:
                remote_filename = self._normalize_remote_path(remote_filename)
        except ValueError as error:
            logging_error(_("Invalid remote file: %(error)s"), {"error": str(error)})
            return False

        mavftp_instance = self._create_mavftp_session()
        if mavftp_instance is None:
            logging_error(_("MAVFTP is not available for file upload"))
            return False

        def put_progress_callback(completion: float | None) -> None:
            if progress_callback is not None and completion is not None:
                progress_callback(mavftp_instance.write_acked_bytes, mavftp_instance.write_file_size)

        try:
            if not os.path.isfile(local_filename):
                logging_error(_("Local file does not exist or is not a regular file: %(local)s"), {"local": local_filename})
                return False

            cached_parent = self._verified_remote_directories.intersection(self._remote_parent_directories(remote_filename))
            for attempt in range(2 if cached_parent else 1):
                if not self._ensure_remote_directory_exists(mavftp_instance, remote_filename):
                    return False

                put_ret = mavftp_instance.cmd_put([local_filename, remote_filename], progress_callback=put_progress_callback)
                ret = (
                    mavftp_instance.process_ftp_reply("put", timeout=self._upload_timeout(local_filename))
                    if put_ret.error_code == FtpError.Success
                    else put_ret
                )
                if ret.error_code != FtpError.Success:
                    if ret.error_code == FtpError.FileNotFound and attempt == 0 and cached_parent:
                        self._verified_remote_directories.clear()
                        continue
                    ret.display_message()
                    return False
                logging_info(
                    _("Successfully uploaded %(local)s to %(remote)s"), {"local": local_filename, "remote": remote_filename}
                )
                return True
            return False
        except Exception as e:  # pylint: disable=broad-exception-caught
            try:
                mavftp_instance.cmd_cancel()
            except Exception:  # pylint: disable=broad-exception-caught
                logging_debug("Could not cancel failed MAVFTP upload", exc_info=True)
            logging_error(_("Failed to upload file: %(error)s"), {"error": str(e)})
            return False

    def _upload_timeout(self, local_filename: str) -> float:
        """Return an upload deadline that scales with the local file size."""
        try:
            file_size_kib = os.path.getsize(local_filename) / 1024
        except OSError:
            file_size_kib = 0
        return self.MAVFTP_UPLOAD_TIMEOUT_BASE + (file_size_kib * self.MAVFTP_UPLOAD_TIMEOUT_PER_KIB)

    def _ensure_remote_directory_exists(self, mavftp_instance: "MAVFTP", remote_filename: str) -> bool:
        """
        Ensure all parent directories for a remote MAVFTP file path exist.

        ArduPilot's MAVFTP CreateFile operation fails with "file/directory not found" when the parent
        directory is missing. Create every absolute parent directory before uploading, after normalizing
        the path, and treat "already exists" as success.
        """
        parent_directories = self._remote_parent_directories(remote_filename)
        if not parent_directories:
            return True

        for current_dir in parent_directories:
            if current_dir in self._verified_remote_directories:
                continue
            ret = mavftp_instance.cmd_mkdir([current_dir])
            if ret.error_code == FtpError.Success:
                self._verified_remote_directories.add(current_dir)
                continue
            if ret.error_code == FtpError.FileExists and self._remote_path_is_directory(mavftp_instance, current_dir):
                self._verified_remote_directories.add(current_dir)
                continue
            if ret.error_code != FtpError.Success:
                ret.display_message()
                logging_error(_("Failed to create remote directory %(directory)s"), {"directory": current_dir})
                return False
        return True

    @classmethod
    def _remote_path_is_directory(cls, mavftp_instance: "MAVFTP", remote_path: str) -> bool:
        """Verify that an existing MAVFTP path is a directory."""
        for _attempt in range(cls.REMOTE_DIRECTORY_CHECK_ATTEMPTS):
            listing = mavftp_instance.cmd_list([remote_path])
            if listing.error_code == FtpError.Success:
                return isinstance(getattr(listing, "directory_listing", None), list)
            if listing.error_code != FtpError.RemoteReplyTimeout:
                return False
        return False

    @staticmethod
    def _remote_parent_directories(remote_filename: str) -> list[str]:
        """Return the absolute parent directories that should exist for a remote file path."""
        remote_dir = posixpath.dirname(remote_filename)
        remote_dir = posixpath.normpath(remote_dir)
        if not remote_dir or remote_dir in {".", "/"} or not remote_dir.startswith("/"):
            return []

        current_dir = ""
        parent_directories: list[str] = []
        for part in remote_dir.strip("/").split("/"):
            if not part:
                continue
            current_dir = f"{current_dir}/{part}"
            parent_directories.append(current_dir)
        return parent_directories

    def download_last_flight_log(
        self, local_filename: str, progress_callback: Callable[[int, int], None] | None = None
    ) -> LastLogDownloadResult:
        """Serialize a last-log download and distinguish confirmed absence from failures."""
        with self._mavftp_operation():
            return self._download_last_flight_log(local_filename, progress_callback)

    def _download_last_flight_log(
        self, local_filename: str, progress_callback: Callable[[int, int], None] | None = None
    ) -> LastLogDownloadResult:
        """
        Download the last flight log from the flight controller.

        Args:
            local_filename: Local file path to save the downloaded log
            progress_callback: Optional callback receiving (received bytes, total bytes).
                Total is zero when the remote size is unknown.

        Returns:
            SUCCESS, NO_LOGS (confirmed by listing), or FAILED.

        """
        if self.master is None:
            error_msg = _("No flight controller connected")
            logging_error(error_msg)
            return LastLogDownloadResult.FAILED
        if not self.info.is_mavftp_supported:
            error_msg = _("MAVFTP is not supported by the flight controller")
            logging_error(error_msg)
            return LastLogDownloadResult.FAILED

        mavftp_instance = self._create_mavftp_session()
        if mavftp_instance is None:
            logging_error(_("MAVFTP is not available for file download"))
            return LastLogDownloadResult.FAILED

        try:
            # Try to get the last log number using different methods
            remote_filenumber, confirmed_no_logs = self._get_last_log_number(mavftp_instance)
            if remote_filenumber is None:
                return LastLogDownloadResult.NO_LOGS if confirmed_no_logs else LastLogDownloadResult.FAILED

            downloaded = self._download_log_file(mavftp_instance, remote_filenumber, local_filename, progress_callback)
            return LastLogDownloadResult.SUCCESS if downloaded else LastLogDownloadResult.FAILED

        except Exception as e:  # pylint: disable=broad-exception-caught
            logging_error(_("Error during flight log download: %(error)s"), {"error": str(e)})
            return LastLogDownloadResult.FAILED

    @staticmethod
    def _normalize_remote_path(remote_path: str, *, directory: bool = False) -> str:
        """Preserve the existing backend entry point for the shared path policy."""
        return normalize_remote_path(remote_path, directory=directory)

    @classmethod
    def _remote_child_path(cls, remote_directory: str, filename: str) -> str:
        """Build a safe remote path for a direct child of a remote directory."""
        if not is_safe_remote_entry_name(filename):
            msg = _("Remote directory entries must be regular file names")
            raise ValueError(msg)
        directory = cls._normalize_remote_path(remote_directory, directory=True)
        return posixpath.join(directory, filename)

    def list_remote_files(
        self,
        remote_directory: str = DEFAULT_LOG_DIRECTORY,
    ) -> list[FlightControllerLogFile] | None:
        """Serialize and list files and directories in a remote directory."""
        with self._mavftp_operation():
            return self._list_remote_files(remote_directory)

    # pylint: disable=too-many-return-statements
    def _list_remote_files(  # noqa: PLR0911
        self,
        remote_directory: str = DEFAULT_LOG_DIRECTORY,
    ) -> list[FlightControllerLogFile] | None:
        """List regular files and directories in a remote directory."""
        if self.master is None:
            logging_error(_("No flight controller connected"))
            return None
        if not self.info.is_mavftp_supported:
            logging_error(_("MAVFTP is not supported by the flight controller"))
            return None

        try:
            normalized_directory = self._normalize_remote_path(remote_directory, directory=True)
        except ValueError as error:
            logging_error(_("Invalid remote directory: %(error)s"), {"error": str(error)})
            return None

        mavftp_instance = self._create_mavftp_session()
        if mavftp_instance is None:
            logging_error(_("MAVFTP is not available for file listing"))
            return None

        try:
            result = mavftp_instance.cmd_list([normalized_directory])
            error_code = getattr(result, "error_code", FtpError.Success)
            if error_code == FtpError.FileNotFound:
                raise FileNotFoundError(normalized_directory)
            if error_code != FtpError.Success:
                result.display_message()
                return None
            listing = getattr(result, "directory_listing", None)
            if not isinstance(listing, list):
                logging_error(_("No directory listing found in MAVFTPReturn"))
                return None

            entries: list[FlightControllerLogFile] = []
            typed_listing: list[object] = cast("list[object]", listing)
            for raw_entry in typed_listing:  # pylint: disable=not-an-iterable
                entry = cast("DirectoryEntry", raw_entry)
                try:
                    remote_path = self._remote_child_path(normalized_directory, entry.name)
                except ValueError:
                    logging_warning(_("Skipping invalid remote directory entry: %(name)s"), {"name": entry.name})
                    continue
                entries.append(
                    FlightControllerLogFile(
                        entry.name,
                        remote_path,
                        max(0, int(entry.size_b)),
                        bool(entry.is_dir),
                        entry.mtime,
                    )
                )
            return entries
        except FileNotFoundError:
            raise
        except Exception as error:  # pylint: disable=broad-exception-caught
            logging_error(_("Failed to list remote directory: %(error)s"), {"error": str(error)})
            return None

    def make_remote_directory(self, remote_directory: str) -> bool:
        """Serialize and create a remote directory."""
        with self._mavftp_operation():
            return self._make_remote_directory(remote_directory)

    def _make_remote_directory(self, remote_directory: str) -> bool:  # noqa: PLR0911
        """Create a remote directory, treating an existing directory as success."""
        if self.master is None or not self.info.is_mavftp_supported:
            return False
        try:
            normalized_directory = self._normalize_remote_path(remote_directory, directory=True)
        except ValueError as error:
            logging_error(_("Invalid remote directory: %(error)s"), {"error": str(error)})
            return False
        if normalized_directory == "/":
            return True

        mavftp_instance = self._create_mavftp_session()
        if mavftp_instance is None:
            return False
        try:
            result = mavftp_instance.cmd_mkdir([normalized_directory.rstrip("/")])
            if result.error_code == FtpError.Success:
                self._verified_remote_directories.add(normalized_directory.rstrip("/"))
                return True
            if result.error_code != FtpError.FileExists:
                return False

            # MAVFTP uses FileExists for both an existing directory and a
            # regular file occupying the requested path. Verify the type
            # before treating the result as success.
            is_directory = self._remote_path_is_directory(mavftp_instance, normalized_directory)
            if is_directory:
                self._verified_remote_directories.add(normalized_directory.rstrip("/"))
            return is_directory
        except Exception as error:  # pylint: disable=broad-exception-caught
            logging_error(_("Failed to create remote directory: %(error)s"), {"error": str(error)})
            return False

    def delete_remote_path(self, remote_path: str, is_directory: bool = False) -> bool:
        """Serialize and delete a remote file or directory."""
        with self._mavftp_operation():
            return self._delete_remote_path(remote_path, is_directory)

    def _delete_remote_path(self, remote_path: str, is_directory: bool = False) -> bool:
        """Delete a remote file or an empty remote directory."""
        if self.master is None or not self.info.is_mavftp_supported:
            return False
        try:
            normalized_path = self._normalize_remote_path(remote_path)
            if normalized_path == "/":
                raise ValueError(_("The remote root cannot be deleted"))
        except ValueError as error:
            logging_error(_("Invalid remote path: %(error)s"), {"error": str(error)})
            return False

        mavftp_instance = self._create_mavftp_session()
        if mavftp_instance is None:
            return False
        try:
            # A reply error or timeout does not tell us whether the vehicle
            # applied the mutation before the response was lost.  Do not let
            # a possibly stale positive directory check survive the attempt.
            self._verified_remote_directories.clear()
            result = (
                mavftp_instance.cmd_rmdir([normalized_path]) if is_directory else mavftp_instance.cmd_rm([normalized_path])
            )
            return result.error_code == FtpError.Success
        except Exception as error:  # pylint: disable=broad-exception-caught
            logging_error(_("Failed to delete remote path: %(error)s"), {"error": str(error)})
            return False

    def rename_remote_path(self, remote_path: str, new_remote_path: str) -> bool:
        """Serialize and rename a remote file or directory."""
        with self._mavftp_operation():
            return self._rename_remote_path(remote_path, new_remote_path)

    def _rename_remote_path(self, remote_path: str, new_remote_path: str) -> bool:
        """Rename a remote file or directory."""
        if self.master is None or not self.info.is_mavftp_supported:
            return False
        try:
            normalized_old_path = self._normalize_remote_path(remote_path)
            normalized_new_path = self._normalize_remote_path(new_remote_path)
            if normalized_old_path == "/" or normalized_new_path == "/":
                raise ValueError(_("The remote root cannot be renamed"))
        except ValueError as error:
            logging_error(_("Invalid remote path: %(error)s"), {"error": str(error)})
            return False

        mavftp_instance = self._create_mavftp_session()
        if mavftp_instance is None:
            return False
        try:
            # Rename may have reached the vehicle even when its reply was
            # lost, so invalidate before issuing the uncertain mutation.
            self._verified_remote_directories.clear()
            result = mavftp_instance.cmd_rename([normalized_old_path, normalized_new_path])
            return result.error_code == FtpError.Success
        except Exception as error:  # pylint: disable=broad-exception-caught
            logging_error(_("Failed to rename remote path: %(error)s"), {"error": str(error)})
            return False

    def download_remote_file(
        self,
        remote_path: str,
        local_filename: str,
        progress_callback: Callable[[int, int], None] | None = None,
    ) -> bool:
        """Download a file, reporting received/total bytes (zero total means unknown)."""
        with self._mavftp_operation():
            return self._download_selected_remote_file(remote_path, local_filename, progress_callback)

    def verify_remote_file(self, remote_path: str, local_filename: str) -> bool | None:  # noqa: PLR0911
        """Compare local and remote CRC32; None means a generated file cannot be verified."""
        try:
            normalized_path = self._normalize_remote_path(remote_path)
        except ValueError:
            return False
        sys_path = normalized_path.lstrip("/")
        if "?" in normalized_path:
            return None
        if sys_path.startswith("@SYS/") and sys_path[len("@SYS/") :] not in ("storage.bin", "crash_dump.bin"):
            return None
        with self._mavftp_operation():
            if self.master is None or not self.info.is_mavftp_supported:
                return False
            mavftp_instance = self._create_mavftp_session()
            if mavftp_instance is None:
                return False
            try:
                local_crc = mavftp_instance.local_file_crc(local_filename)
                result = mavftp_instance.cmd_crc([normalized_path], timeout=self._upload_timeout(local_filename))
                if result.error_code != FtpError.Success or mavftp_instance.last_crc is None:
                    logging_warning(_("Could not verify remote file %(remote)s"), {"remote": normalized_path})
                    return False
                return local_crc == mavftp_instance.last_crc
            except (OSError, ValueError) as error:
                logging_warning(
                    _("Could not verify remote file %(remote)s: %(error)s"),
                    {"remote": normalized_path, "error": error},
                )
                return False

    def check_file_upload(self, remote_path: str, local_filename: str) -> FileUploadCheckStatus:
        """Check whether a remote file is current, needs upload, or could not be verified."""
        try:
            normalized_path = self._normalize_remote_path(remote_path)
        except ValueError:
            return FileUploadCheckStatus.VERIFICATION_FAILED
        with self._mavftp_operation():
            return self._check_file_upload_locked(normalized_path, local_filename)

    def _check_file_upload_locked(self, normalized_path: str, local_filename: str) -> FileUploadCheckStatus:  # noqa: PLR0911
        """Perform upload preflight while the MAVFTP lock is held."""
        if self.master is None or not self.info.is_mavftp_supported:
            return FileUploadCheckStatus.VERIFICATION_FAILED
        try:
            # A missing file may not reply to CalcFileCRC32 at all. List its
            # parent first so absent targets never incur a CRC timeout.
            try:
                entries = self._list_remote_files(posixpath.dirname(normalized_path))
            except FileNotFoundError:
                return FileUploadCheckStatus.NEEDS_UPLOAD  # The parent directory does not exist yet.
            if entries is None:
                return FileUploadCheckStatus.VERIFICATION_FAILED
            # Reuse verified parent directories during upload. The transfer call
            # repeats preflight while holding this same lock before writing.
            self._verified_remote_directories.update(self._remote_parent_directories(normalized_path))
            needs_upload = self._remote_target_needs_upload(normalized_path, local_filename, entries)
            if needs_upload is None:
                return FileUploadCheckStatus.VERIFICATION_FAILED
            if needs_upload:
                return FileUploadCheckStatus.NEEDS_UPLOAD
            return FileUploadCheckStatus.ALREADY_CURRENT
        except Exception as error:  # pylint: disable=broad-exception-caught
            logging_warning(
                _("Could not verify remote file %(remote)s: %(error)s"),
                {"remote": normalized_path, "error": error},
            )
            return FileUploadCheckStatus.VERIFICATION_FAILED

    def upload_file_if_needed(
        self,
        local_filename: str,
        remote_filename: str,
        progress_callback: Callable[[int, int], None] | None = None,
    ) -> FileUploadResult:
        """Recheck remote state and upload atomically relative to other MAVFTP operations."""
        try:
            normalized_path = self._normalize_remote_path(remote_filename)
        except ValueError:
            return FileUploadResult.VERIFICATION_FAILED
        with self._mavftp_operation():
            local_status = self._local_upload_file_status(local_filename)
            if local_status is not None:
                return local_status
            status = self._check_file_upload_locked(normalized_path, local_filename)
            if status is FileUploadCheckStatus.ALREADY_CURRENT:
                return FileUploadResult.ALREADY_CURRENT
            if status is FileUploadCheckStatus.VERIFICATION_FAILED:
                return FileUploadResult.VERIFICATION_FAILED
            return (
                FileUploadResult.UPLOADED
                if self._upload_file(local_filename, normalized_path, progress_callback)
                else FileUploadResult.UPLOAD_FAILED
            )

    @staticmethod
    def _local_upload_file_status(local_filename: str) -> FileUploadResult | None:
        """Return a local-file failure status, or None when the file is ready."""
        try:
            if not os.path.isfile(local_filename):
                return FileUploadResult.LOCAL_FILE_MISSING
            if os.path.getsize(local_filename) == 0:
                return FileUploadResult.EMPTY_LOCAL_FILE
        except OSError:
            return FileUploadResult.LOCAL_FILE_MISSING
        return None

    def _remote_target_needs_upload(
        self,
        normalized_path: str,
        local_filename: str,
        entries: list[FlightControllerLogFile],
    ) -> bool | None:
        """Compare a listed remote file with its local upload candidate."""
        target = next((entry for entry in entries if entry.remote_path == normalized_path), None)
        if target is None:
            return True
        if target.is_directory:
            return None  # A directory cannot be safely overwritten as a file.

        local_size = os.path.getsize(local_filename)
        if local_size == 0:
            return None  # There is no useful local file to upload.
        if target.size_bytes != local_size:
            return True  # An empty or partial remote file needs no CRC request.
        return self._remote_crc_needs_upload(normalized_path, local_filename)

    def _remote_crc_needs_upload(self, normalized_path: str, local_filename: str) -> bool | None:
        """Compare CRCs when the listed remote file matches the local file size."""
        mavftp_instance = self._create_mavftp_session()
        if mavftp_instance is None:
            return None
        local_crc = mavftp_instance.local_file_crc(local_filename)
        result = mavftp_instance.cmd_crc([normalized_path], timeout=self._upload_timeout(local_filename))
        if result.error_code == FtpError.FileNotFound:
            return True
        if result.error_code != FtpError.Success or mavftp_instance.last_crc is None:
            logging_warning(_("Could not verify remote file %(remote)s"), {"remote": normalized_path})
            return None
        return local_crc != mavftp_instance.last_crc

    def _download_selected_remote_file(
        self,
        remote_path: str,
        local_filename: str,
        progress_callback: Callable[[int, int], None] | None = None,
    ) -> bool:
        """Download one explicitly selected remote file."""
        if self.master is None:
            logging_error(_("No flight controller connected"))
            return False
        if not self.info.is_mavftp_supported:
            logging_error(_("MAVFTP is not supported by the flight controller"))
            return False

        try:
            normalized_remote_path = self._normalize_remote_path(remote_path)
        except ValueError as error:
            logging_error(_("Invalid remote file: %(error)s"), {"error": str(error)})
            return False

        mavftp_instance = self._create_mavftp_session()
        if mavftp_instance is None:
            logging_error(_("MAVFTP is not available for file download"))
            return False

        return self._download_remote_file(
            mavftp_instance,
            normalized_remote_path,
            local_filename,
            progress_callback,
        )

    def _get_last_log_number(
        self,
        mavftp_instance: "MAVFTP",  # pyright: ignore[reportInvalidTypeForm]
    ) -> tuple[int | None, bool]:
        """
        Get the last log number without probing a confirmed empty directory.

        Args:
            mavftp_instance: MAVFTP object for file operations

        Returns:
            Last log number and whether its absence was confirmed by a listing.

        """
        # Method 1: Try to get LASTLOG.TXT
        log_number = self._get_log_number_from_lastlog_txt(mavftp_instance)
        if log_number is not None:
            return log_number, False

        # Method 2: Try to list the logs directory and find the highest numbered log
        log_number, listing_available = self._get_log_number_from_directory_listing(mavftp_instance)
        if log_number is not None:
            return log_number, False

        # A successful listing with no numbered logs is authoritative. Only probe
        # when the directory could not be listed at all.
        if listing_available:
            return None, True

        log_number = self._get_log_number_by_scanning(mavftp_instance)
        if log_number is not None:
            return log_number, False

        logging_error(_("Could not determine the last log number using any method"))
        return None, False

    def _get_log_number_from_lastlog_txt(
        self,
        mavftp_instance: "MAVFTP",  # pyright: ignore[reportInvalidTypeForm]
    ) -> int | None:
        """
        Try to get the log number from LASTLOG.TXT file.

        Args:
            mavftp_instance: MAVFTP object for file operations

        Returns:
            Optional[int]: Log number from LASTLOG.TXT, or None if not available

        """
        logging_info(_("Trying to get log number from LASTLOG.TXT"))
        try:
            with TemporaryDirectory() as directory:
                temp_lastlog_file = os.path.join(directory, "LASTLOG.TXT")
                mavftp_instance.cmd_get(["/APM/LOGS/LASTLOG.TXT", temp_lastlog_file])
                ret = mavftp_instance.process_ftp_reply("OpenFileRO", timeout=self.MAVFTP_FILE_OPERATION_TIMEOUT)
                if ret.error_code != FtpError.Success:
                    logging_warning(_("LASTLOG.TXT not available, trying alternative methods"))
                    return None

                return self._extract_log_number_from_file(temp_lastlog_file)
        except Exception as e:  # pylint: disable=broad-exception-caught
            logging_warning(_("Failed to get log number from LASTLOG.TXT: %(error)s"), {"error": str(e)})
            return None

    def _get_log_number_from_directory_listing(
        self,
        mavftp_instance: "MAVFTP",  # pyright: ignore[reportInvalidTypeForm]
    ) -> tuple[int | None, bool]:
        """
        Try to get the highest log number by listing the logs directory using MAVFTP.

        Args:
            mavftp_instance: MAVFTP object for file operations

        Returns:
            Number (if found) and whether the listing conclusively completed.

        """
        logging_info(_("Trying to get log number from directory listing"))
        try:
            result = mavftp_instance.cmd_list(["/APM/LOGS/"])
            error_code = getattr(result, "error_code", FtpError.Success)
            if error_code == FtpError.FileNotFound:
                return None, True
            if error_code != FtpError.Success:
                return None, False
            listing = getattr(result, "directory_listing", None)
            if not isinstance(listing, list):
                logging_error(_("No directory listing found in MAVFTPReturn"))
                return None, False
            highest = -1
            for entry in listing:
                name = entry.name
                # Typical log file names: 00000036.BIN, 00000037.BIN, etc.
                if name.endswith(".BIN") and name[:8].isdigit():
                    try:
                        log_num = int(name[:8])
                        highest = max(highest, log_num)
                    except ValueError:
                        continue
            if highest != -1:
                logging_info(_("Highest log number found: %(number)d"), {"number": highest})
                return highest, True
            logging_error(_("No log files found in directory listing"))
            return None, True
        except Exception as e:  # pylint: disable=broad-exception-caught
            logging_warning(_("Failed to get log number from directory listing: %(error)s"), {"error": str(e)})
            return None, False

    def _get_log_number_by_scanning(
        self,
        mavftp_instance: "MAVFTP",  # pyright: ignore[reportInvalidTypeForm]
    ) -> int | None:
        """Probe numbered log filenames only when the directory listing is unavailable."""
        logging_info(_("Trying to find log number using binary search"))
        try:
            low = 1
            high = 9999
            last_found = None
            deadline = monotonic() + self.MAVFTP_LOG_SCAN_BUDGET_SECONDS

            while low <= high:
                remaining = deadline - monotonic()
                if remaining <= 0:
                    logging_warning(_("Stopped probing log numbers after the time budget expired"))
                    return None
                mid = (low + high) // 2
                remote_filename = f"/APM/LOGS/{mid:08}.BIN"
                with TemporaryDirectory() as directory:
                    mavftp_instance.cmd_get([remote_filename, os.path.join(directory, "probe.bin")])
                    ret = mavftp_instance.process_ftp_reply(
                        "OpenFileRO", timeout=min(self.MAVFTP_FILE_OPERATION_TIMEOUT_SHORT, remaining)
                    )

                if ret.error_code == FtpError.Success:
                    last_found = mid
                    low = mid + 1
                    logging_debug(_("Log %(number)d exists, searching higher"), {"number": mid})
                else:
                    high = mid - 1
                    logging_debug(_("Log %(number)d doesn't exist, searching lower"), {"number": mid})

            if last_found is not None:
                logging_info(_("Found highest log number using binary search: %(number)d"), {"number": last_found})
                return last_found

            logging_warning(_("No log files found using binary search"))
            return None
        except Exception as e:  # pylint: disable=broad-exception-caught
            logging_warning(_("Failed to scan for log numbers using binary search: %(error)s"), {"error": str(e)})
            return None

    def _download_log_file(
        self,
        mavftp_instance: "MAVFTP",  # pyright: ignore[reportInvalidTypeForm]
        remote_filenumber: int,
        local_filename: str,
        get_progress_callback: Callable[[int, int], None] | None,
    ) -> bool:
        """Download a numbered flight log with byte progress updates."""
        remote_filename = f"/APM/LOGS/{remote_filenumber:08}.BIN"
        return self._download_remote_file(
            mavftp_instance,
            remote_filename,
            local_filename,
            get_progress_callback,
        )

    def _download_remote_file(
        self,
        mavftp_instance: "MAVFTP",  # pyright: ignore[reportInvalidTypeForm]
        remote_filename: str,
        local_filename: str,
        get_progress_callback: Callable[[int, int], None] | None,
    ) -> bool:
        """Download an explicitly named remote file through MAVFTP."""
        logging_info(_("Downloading flight log %(remote)s to %(local)s"), {"remote": remote_filename, "local": local_filename})

        received_bytes = 0

        def report_bytes(completion: float | None) -> None:
            nonlocal received_bytes
            # MAVFTP sends None after clearing counters during failed-session cleanup.
            if completion is None:
                return
            received_bytes = mavftp_instance.read_total
            if get_progress_callback is not None:
                total = mavftp_instance.remote_file_size if mavftp_instance.remote_size_known else 0
                get_progress_callback(received_bytes, total)

        try:
            # Download the actual log file
            mavftp_instance.cmd_get([remote_filename, local_filename], progress_callback=report_bytes)
            ret = mavftp_instance.process_ftp_reply("OpenFileRO", timeout=0)  # No timeout for large log files
            if ret.error_code != FtpError.Success:
                logging_error(_("Failed to download flight log %(remote)s"), {"remote": remote_filename})
                ret.display_message()
                return False

            if get_progress_callback is not None:
                # EOF supplies the exact size even for generated/unknown-size files.
                try:
                    get_progress_callback(received_bytes, received_bytes)
                except Exception:  # pylint: disable=broad-exception-caught
                    logging_debug("Could not display final MAVFTP download progress", exc_info=True)
            logging_info(_("Successfully downloaded flight log to %(local)s"), {"local": local_filename})
            return True
        except Exception as e:  # pylint: disable=broad-exception-caught
            try:
                mavftp_instance.cmd_cancel()
            except Exception:  # pylint: disable=broad-exception-caught
                logging_debug("Could not cancel failed MAVFTP download", exc_info=True)
            logging_error(_("Failed to download log file: %(error)s"), {"error": str(e)})
            return False

    def _extract_log_number_from_file(self, temp_lastlog_file: str) -> int | None:
        """
        Extract log number from LASTLOG.TXT file and clean up the temporary file.

        Args:
            temp_lastlog_file: Path to the file containing the log number

        Returns:
            Optional[int]: Log number from the file, or None if not found or parsing failed

        """
        try:
            with open(temp_lastlog_file, encoding="UTF-8") as file:
                file_contents = file.readline()
                return int(file_contents.strip())
        except (FileNotFoundError, ValueError) as e:
            logging_error(_("Could not extract last log file number from LASTLOG.TXT: %(error)s"), {"error": str(e)})
            return None
        finally:
            # Clean up the temporary file
            if os.path.exists(temp_lastlog_file):
                os.remove(temp_lastlog_file)
