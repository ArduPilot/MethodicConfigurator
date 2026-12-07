"""
Coordinate configured file uploads without depending on the editor UI.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

from collections.abc import Callable, Collection, Sequence
from dataclasses import dataclass
from enum import Enum, auto
from functools import partial
from logging import warning as logging_warning

from ardupilot_methodic_configurator import _
from ardupilot_methodic_configurator.backend_flightcontroller_protocols import FileUploadCheckStatus, FileUploadResult

ProgressCallback = Callable[[int, int], None]
ProgressCallbackFactory = Callable[[], ProgressCallback | None]
FileUploadCheck = Callable[[str, str], FileUploadCheckStatus]
FileUpload = Callable[[str, str, ProgressCallback | None], FileUploadResult]
UploadTask = Callable[[ProgressCallback], FileUploadResult]
UploadExecutor = Callable[[UploadTask, int, ProgressCallback], FileUploadResult]


class FileUploadDisposition(Enum):
    """Per-file outcome of coordinating a configured upload."""

    AWAITING_DOWNLOAD = auto()
    LOCAL_FILE_MISSING = auto()
    EMPTY_LOCAL_FILE = auto()
    NO_CONNECTION = auto()
    ALREADY_CURRENT = auto()
    VERIFICATION_FAILED = auto()
    USER_DECLINED = auto()
    UPLOADED = auto()
    UPLOAD_FAILED = auto()


_UPLOAD_DISPOSITION_BY_RESULT = {
    FileUploadResult.ALREADY_CURRENT: FileUploadDisposition.ALREADY_CURRENT,
    FileUploadResult.VERIFICATION_FAILED: FileUploadDisposition.VERIFICATION_FAILED,
    FileUploadResult.LOCAL_FILE_MISSING: FileUploadDisposition.LOCAL_FILE_MISSING,
    FileUploadResult.EMPTY_LOCAL_FILE: FileUploadDisposition.EMPTY_LOCAL_FILE,
    FileUploadResult.UPLOADED: FileUploadDisposition.UPLOADED,
    FileUploadResult.UPLOAD_FAILED: FileUploadDisposition.UPLOAD_FAILED,
}


@dataclass(frozen=True)
class FileUploadOutcome:
    """Outcome associated with one configured local-to-remote file pair."""

    local_filename: str
    remote_filename: str
    disposition: FileUploadDisposition


@dataclass(frozen=True)
class _UploadCallbacks:
    """Interaction and execution boundaries for one configured-upload attempt."""

    confirm: Callable[[str, str], bool]
    progress_factory: ProgressCallbackFactory
    execute: UploadExecutor | None


class FileUploadWorkflow:  # pylint: disable=too-few-public-methods
    """Apply upload policy using injected filesystem, transport, and interaction callbacks."""

    def __init__(
        self,
        file_size: Callable[[str], int | None],
        is_connected: Callable[[], bool],
        check_upload: FileUploadCheck,
        upload_if_needed: FileUpload,
    ) -> None:
        self._file_size = file_size
        self._is_connected = is_connected
        self._check_upload = check_upload
        self._upload_if_needed = upload_if_needed
        self._upload_active = False

    def upload_files(
        self,
        files: Sequence[tuple[str, str]],
        download_filenames: Collection[str],
        confirm_upload: Callable[[str, str], bool],
        get_progress_callback: ProgressCallbackFactory,
        *,
        run_upload: UploadExecutor | None = None,
    ) -> list[FileUploadOutcome]:
        """Return an outcome for each file processed, continuing after individual failures."""
        if self._upload_active:
            msg = _("Another file operation is already in progress.")
            raise RuntimeError(msg)
        self._upload_active = True
        try:
            return self._upload_files(
                files, download_filenames, _UploadCallbacks(confirm_upload, get_progress_callback, run_upload)
            )
        finally:
            self._upload_active = False

    def _upload_files(
        self,
        files: Sequence[tuple[str, str]],
        download_filenames: Collection[str],
        callbacks: _UploadCallbacks,
    ) -> list[FileUploadOutcome]:
        """Process the batch while retaining ownership across callbacks."""
        outcomes: list[FileUploadOutcome] = []
        for local_filename, remote_filename in files:
            outcome = self._upload_file(
                local_filename,
                remote_filename,
                local_filename in download_filenames,
                callbacks,
            )
            outcomes.append(outcome)
            if outcome.disposition is FileUploadDisposition.NO_CONNECTION:
                break
        return outcomes

    # pylint: disable=too-many-return-statements
    def _upload_file(  # noqa: PLR0911
        self,
        local_filename: str,
        remote_filename: str,
        is_download_configured: bool,
        callbacks: _UploadCallbacks,
    ) -> FileUploadOutcome:
        try:
            local_file_size = self._file_size(local_filename)
        except OSError as error:
            logging_warning("Could not read upload file %s: %s", local_filename, error)
            return FileUploadOutcome(local_filename, remote_filename, FileUploadDisposition.LOCAL_FILE_MISSING)
        local_disposition = self._get_local_file_disposition(local_file_size, is_download_configured)
        if local_disposition is not None:
            return FileUploadOutcome(local_filename, remote_filename, local_disposition)
        if not self._is_connected():
            return FileUploadOutcome(local_filename, remote_filename, FileUploadDisposition.NO_CONNECTION)

        try:
            check_status = self._check_upload(remote_filename, local_filename)
        except (OSError, RuntimeError) as error:
            logging_warning("Could not check upload target %s: %s", remote_filename, error)
            return FileUploadOutcome(local_filename, remote_filename, FileUploadDisposition.VERIFICATION_FAILED)
        if check_status is not FileUploadCheckStatus.NEEDS_UPLOAD:
            disposition = (
                FileUploadDisposition.ALREADY_CURRENT
                if check_status is FileUploadCheckStatus.ALREADY_CURRENT
                else FileUploadDisposition.VERIFICATION_FAILED
            )
            return FileUploadOutcome(local_filename, remote_filename, disposition)
        if not callbacks.confirm(local_filename, remote_filename):
            return FileUploadOutcome(local_filename, remote_filename, FileUploadDisposition.USER_DECLINED)

        try:
            upload_result = self._upload_with_lazy_progress(local_filename, remote_filename, local_file_size or 0, callbacks)
        except (OSError, RuntimeError) as error:
            logging_warning("Could not upload file %s to %s: %s", local_filename, remote_filename, error)
            return FileUploadOutcome(local_filename, remote_filename, FileUploadDisposition.UPLOAD_FAILED)
        return FileUploadOutcome(local_filename, remote_filename, _UPLOAD_DISPOSITION_BY_RESULT[upload_result])

    # pylint: enable=too-many-arguments,too-many-positional-arguments,too-many-return-statements

    @staticmethod
    def _get_local_file_disposition(
        local_file_size: int | None,
        is_download_configured: bool,
    ) -> FileUploadDisposition | None:
        if local_file_size is None:
            return (
                FileUploadDisposition.AWAITING_DOWNLOAD if is_download_configured else FileUploadDisposition.LOCAL_FILE_MISSING
            )
        if local_file_size == 0:
            return FileUploadDisposition.EMPTY_LOCAL_FILE
        return None

    def _upload_with_lazy_progress(
        self,
        local_filename: str,
        remote_filename: str,
        local_file_size: int,
        callbacks: _UploadCallbacks,
    ) -> FileUploadResult:
        """Create progress on demand; an executor may announce transfer start before I/O."""
        progress_callback: ProgressCallback | None = None
        progress_callback_created = False

        def forward_upload_progress(current: int, total: int) -> None:
            nonlocal progress_callback, progress_callback_created
            if not progress_callback_created:
                progress_callback_created = True
                progress_callback = callbacks.progress_factory()
            if progress_callback is not None:
                progress_callback(current, total)

        task = partial(self._upload_if_needed, local_filename, remote_filename)
        if callbacks.execute is not None:
            return callbacks.execute(task, local_file_size, forward_upload_progress)
        return task(forward_upload_progress)
