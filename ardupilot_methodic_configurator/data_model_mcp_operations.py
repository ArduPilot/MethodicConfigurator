"""
Coordinate editor navigation, live controller reads, file transfers and flight-log analysis.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

from collections.abc import Callable
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path, PurePosixPath
from typing import TYPE_CHECKING, Any, Literal, Protocol, TypeVar
from uuid import uuid4

from ardupilot_methodic_configurator import _, backend_mcp_files
from ardupilot_methodic_configurator.backend_bin_log import extract_log
from ardupilot_methodic_configurator.backend_filesystem_vehicle_components import canonical_vehicle_type
from ardupilot_methodic_configurator.backend_flightcontroller_files import (
    LastLogDownloadResult,
    LoadedStepFiles,
    is_safe_local_entry_name,
    normalize_remote_path,
)
from ardupilot_methodic_configurator.data_model_local_path_policy import LocalPathPolicy
from ardupilot_methodic_configurator.data_model_mcp_dto import McpErrorCode, McpRequestError, WireResult
from ardupilot_methodic_configurator.data_model_mcp_log_report import LogIdentity, build_detail_page, build_log_report
from ardupilot_methodic_configurator.data_model_mcp_services import AmcMcpServices, Result, bounded
from ardupilot_methodic_configurator.data_model_stages import cancellable_stages, current_stages
from ardupilot_methodic_configurator.log_analysis.backend_log_analysis import analyze_log_data
from ardupilot_methodic_configurator.log_analysis.data_model_log_analysis import LogSummary, validate_log_matches_vehicle

if TYPE_CHECKING:
    import os

    from ardupilot_methodic_configurator.backend_flightcontroller_files import FlightControllerLogFile
    from ardupilot_methodic_configurator.data_model_parameter_editor import LogAnalysisInputs, ParameterEditor

T = TypeVar("T")
MAX_LOG_SIZE_BYTES = 2 * 1024**3


class RunWorker(Protocol):  # pylint: disable=too-few-public-methods
    """Run an operation outside Tk and return the result on the caller's thread."""

    def __call__(self, work: Callable[[], T]) -> T: ...


@dataclass
class LogAnalysisPipeline:
    """Worker stages used to analyze a log against the current project."""

    max_log_size_bytes: int = MAX_LOG_SIZE_BYTES

    def validate_path(self, local: Path) -> "os.stat_result":
        """Check the input before extracting or loading metadata."""
        stat = backend_mcp_files.require_file(local, "Log does not exist.")
        if local.suffix.lower() != ".bin" or stat.st_size > self.max_log_size_bytes:
            raise McpRequestError(
                McpErrorCode.PATH_NOT_ALLOWED, f"Expected a .bin log of at most {self.max_log_size_bytes} bytes."
            )
        return stat

    extract = staticmethod(extract_log)
    load_metadata = staticmethod(backend_mcp_files.load_log_metadata)
    analyze = staticmethod(analyze_log_data)


@dataclass(frozen=True, slots=True)
class WindowContext:
    """Capabilities and analysis cache shared only while this project window is bound."""

    vehicle_directory: Callable[[], str]
    analysis_inputs: Callable[[], "LogAnalysisInputs"]
    editor: "ParameterEditor | None" = None
    paths: LocalPathPolicy = field(default_factory=LocalPathPolicy)
    show_report: Callable[[LogSummary], object] = lambda _summary: None
    analysis: LogAnalysisPipeline = field(default_factory=LogAnalysisPipeline)
    log_cache: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class OperationContext:
    """Callbacks and cancellation state for exactly one invocation."""

    window: WindowContext
    run_worker: RunWorker
    check_request: Callable[[], None]
    ask_user: Callable[[str], bool]
    # Controller callbacks must return normally so MAVFTP can finish its current operation.
    notify_progress: Callable[[int, int], None] | None = None

    def confirm(self, message: str) -> None:
        self.check_request()
        accepted = self.ask_user(message)
        self.check_request()
        if not accepted:
            raise McpRequestError(McpErrorCode.USER_DECLINED, "The user declined in AMC.")

    def cancellable_progress(self, current: int, total: int) -> None:
        """Local extraction can abort safely at each progress update."""
        self.check_request()
        if self.notify_progress is not None:
            self.notify_progress(current, total)


@dataclass(frozen=True, slots=True)
class AmcMcpOperations:
    """Handle tool requests against the current project and optional controller."""

    context: OperationContext

    @property
    def editor(self) -> "ParameterEditor":
        editor = self.context.window.editor
        if editor is None:
            raise McpRequestError(McpErrorCode.FC_NOT_CONNECTED, "No controller is available in this window.")
        return editor

    def _local(self, path: str) -> Path:
        return self.context.window.paths.resolve(path, self.context.window.vehicle_directory())

    def _remote(self, path: str, *, root: bool = False) -> str:
        if not self.editor.is_fc_link_connected:
            raise McpRequestError(McpErrorCode.FC_NOT_CONNECTED, "Connect the flight controller first.")
        if not self.editor.is_mavftp_supported:
            raise McpRequestError(McpErrorCode.MAVFTP_NOT_SUPPORTED, "MAVFTP is unavailable.")
        try:
            path = normalize_remote_path(path)
        except ValueError as exc:
            raise McpRequestError(McpErrorCode.PATH_NOT_ALLOWED, str(exc)) from exc
        if path == "/" and not root:
            raise McpRequestError(McpErrorCode.PATH_NOT_ALLOWED, "Remote root is not a file or mutable directory.")
        return path

    def _transfer(self, operation: Callable[[], T]) -> T:
        def transfer() -> T:
            self.context.check_request()
            return operation()

        result = self.context.run_worker(transfer)
        if result is None or result is False:
            raise McpRequestError(McpErrorCode.REMOTE_ERROR, "The flight controller did not acknowledge the operation.")
        return result

    def _list_remote_files(self, directory: str, *, missing_ok: bool = False) -> list["FlightControllerLogFile"]:
        try:
            files = self.editor.get_remote_files(directory)
        except FileNotFoundError as exc:
            if missing_ok:
                return []
            raise McpRequestError(
                McpErrorCode.FILE_NOT_FOUND, "Remote directory does not exist.", remote_dir=directory
            ) from exc
        if files is None:
            raise McpRequestError(McpErrorCode.REMOTE_ERROR, "Directory listing failed.", remote_dir=directory)
        return files

    def amc_ftp_list(self, remote_dir: str = "/", offset: int = 0) -> WireResult:
        """List up to 1,000 remote entries. Pass next_offset as offset until it is null."""
        path = self._remote(remote_dir, root=True)
        files = self.context.run_worker(partial(self._list_remote_files, path))
        if not 0 <= offset <= len(files):
            raise McpRequestError(McpErrorCode.INVALID_VALUE, "Offset is outside the directory listing.")
        end = offset + 1000
        next_offset = end if end < len(files) else None
        return WireResult.success(entries=files[offset:end], truncated=next_offset is not None, next_offset=next_offset)

    def amc_ftp_mkdir(self, remote_dir: str) -> WireResult:
        """Create a controller directory after confirmation in AMC."""
        path = self._remote(remote_dir)
        self.context.confirm(f"{_('New remote directory')}\n\n{path}")
        self._transfer(partial(self.editor.make_remote_directory, path))
        return WireResult.success(remote_path=path)

    def amc_ftp_delete(self, remote_path: str, is_directory: bool = False) -> WireResult:
        """Delete a file or empty directory after confirmation in AMC. Deletion is non-recursive."""
        path = self._remote(remote_path)
        entry_type = _("Directory") if is_directory else _("File")
        self.context.confirm(f"{_('Delete remote entries?')}\n\n{entry_type}\n{path}")
        self._transfer(partial(self.editor.delete_remote_path, path, is_directory))
        return WireResult.success(remote_path=path)

    def amc_ftp_rename(self, remote_path: str, new_remote_path: str) -> WireResult:
        """Rename one remote entry within its directory after confirmation in AMC."""
        old, new = self._remote(remote_path), self._remote(new_remote_path)
        if PurePosixPath(old).parent != PurePosixPath(new).parent:
            raise McpRequestError(McpErrorCode.PATH_NOT_ALLOWED, "Rename within one directory.")
        self.context.confirm(f"{_('Rename remote entry')}\n\n{old} → {new}")
        self._transfer(partial(self.editor.rename_remote_path, old, new))
        return WireResult.success(remote_path=new)

    def amc_ftp_verify(self, local_path: str, remote_path: str) -> WireResult:
        """Compare a local file with the controller file's CRC."""
        local, remote = self._local(local_path), self._remote(remote_path)
        backend_mcp_files.require_file(local)
        return WireResult.success(
            verified=self.context.run_worker(partial(self.editor.verify_remote_file, remote, str(local)))
        )

    def amc_ftp_upload(self, local_path: str, remote_path: str, overwrite: bool = False) -> WireResult:
        """Upload a local file to the controller after confirmation in AMC."""
        local, remote = self._local(local_path), self._remote(remote_path)
        backend_mcp_files.require_file(local)
        message = f"{_('Upload file to FC')}\n\n{local} → {remote}"
        if overwrite:
            message += f"\n\n{_('Uploading may overwrite remote files. Continue?')}"
        self.context.confirm(message)

        def transfer() -> WireResult:
            target = PurePosixPath(remote)
            files = self._list_remote_files(str(target.parent), missing_ok=True)
            # The controller may use a case-insensitive filesystem.
            target_name = target.name.casefold()
            if any(f.name.casefold() == target_name and (f.is_directory or not overwrite) for f in files):
                raise McpRequestError(McpErrorCode.REMOTE_ERROR, "Destination already exists.")
            self.context.check_request()
            if not self.editor.upload_file_to_fc(str(local), remote, self.context.notify_progress):
                raise McpRequestError(McpErrorCode.REMOTE_ERROR, "Upload failed.")
            self.context.check_request()
            verified = self.editor.verify_remote_file(remote, str(local))
            if verified is False:
                raise McpRequestError(
                    McpErrorCode.REMOTE_ERROR,
                    "The file was uploaded, but CRC verification failed.",
                    remote_path=remote,
                    uploaded=True,
                    verified=False,
                )
            return WireResult.success(remote_path=remote, verified=verified)

        return self._transfer(transfer)

    def amc_ftp_download(
        self,
        remote_paths: list[str],
        local_dir: str = "logs",
        overwrite: bool = False,
        verify_crc: bool = True,
    ) -> WireResult:
        """Download remote files into an allowed directory. Existing files require explicit overwrite."""
        root = self._local(local_dir)
        if not 1 <= len(remote_paths) <= 50:
            raise McpRequestError(McpErrorCode.INVALID_VALUE, "Provide between 1 and 50 remote paths.")
        steps = LoadedStepFiles(self.editor.loaded_step_paths())
        plan = []
        destinations: set[Path | tuple[int, int]] = set()
        for remote in map(self._remote, remote_paths):
            name = PurePosixPath(remote).name
            if not is_safe_local_entry_name(name):
                raise McpRequestError(McpErrorCode.PATH_NOT_ALLOWED, "Unsafe local filename.")
            destination = self._local(str(root / name))
            if steps.contains(destination):
                raise McpRequestError(
                    McpErrorCode.PATH_NOT_ALLOWED,
                    "Cannot replace a loaded configuration step. Choose a different destination.",
                )
            existing = backend_mcp_files.download_destination(destination, overwrite=overwrite)
            destinations.add(destination if existing is None else (existing.st_dev, existing.st_ino))
            plan.append((remote, destination, existing))

        if len(destinations) != len(plan):
            raise McpRequestError(McpErrorCode.PATH_NOT_ALLOWED, "Multiple downloads have the same local filename.")
        for remote, destination, existing in plan:
            if existing is not None:
                self.context.confirm(f"{_('Overwrite existing local entries?')}\n\n{remote} → {destination}")

        def transfer() -> WireResult:
            files = []
            for index, (remote, destination, existing) in enumerate(plan):
                self.context.check_request()
                try:
                    file = self._download_one(
                        remote, destination, existing=existing, verify_crc=verify_crc, batch=(index, len(plan))
                    )
                except (McpRequestError, OSError) as exc:
                    if isinstance(exc, McpRequestError) and exc.code == McpErrorCode.TIMEOUT:
                        raise
                    file = {
                        "remote_path": remote,
                        "local_path": str(destination),
                        "status": "error",
                        "message": str(exc),
                        "size_bytes": None,
                        "verified": None,
                    }
                files.append(file)
            if any(file["status"] == "error" for file in files):
                return WireResult.failure(McpErrorCode.REMOTE_ERROR, "One or more downloads failed.", files=files)
            return WireResult.success(files=files)

        return self._transfer(transfer)

    def _download_one(
        self, remote: str, destination: Path, *, existing: "os.stat_result | None", verify_crc: bool, batch: tuple[int, int]
    ) -> dict[str, Any]:
        def report(current: int, total: int) -> None:
            index, count = batch
            if self.context.notify_progress is None:
                return
            if count == 1:
                self.context.notify_progress(current, total)
            elif total > 0:
                # Each file contributes 100 units, regardless of its byte count.
                self.context.notify_progress(index * 100 + min(100, current * 100 // total), count * 100)

        with backend_mcp_files.staged_download(destination.parent) as tmp:
            if not self.editor.download_remote_file(remote, str(tmp), report):
                raise McpRequestError(McpErrorCode.REMOTE_ERROR, "Download failed.")
            self.context.check_request()
            verified = self.editor.verify_remote_file(remote, str(tmp)) if verify_crc else None
            if verified is False:
                raise McpRequestError(McpErrorCode.REMOTE_ERROR, "Downloaded CRC mismatch.")
            size = backend_mcp_files.publish_download(
                tmp, destination, existing=existing, check_request=self.context.check_request
            )
            return {
                "remote_path": remote,
                "local_path": str(destination),
                "size_bytes": size,
                "verified": verified,
                "status": "downloaded",
                "message": "",
            }

    def amc_ftp_download_last_log(self, local_dir: str = "logs") -> WireResult:
        """Download the most recent flight log using a new local filename."""
        self._remote("/", root=True)
        directory = self._local(local_dir)

        def transfer() -> WireResult:
            path = directory / f"flight-{uuid4().hex}.bin"
            with backend_mcp_files.staged_download(directory) as staged:
                outcome = self.editor.download_last_flight_log(str(staged), self.context.notify_progress)
                self.context.check_request()
                if outcome != LastLogDownloadResult.SUCCESS:
                    raise McpRequestError(McpErrorCode.REMOTE_ERROR, "Last flight log could not be downloaded.")
                backend_mcp_files.publish_download(staged, path, existing=None, check_request=self.context.check_request)
            return WireResult.success(local_path=str(path))

        return self._transfer(transfer)

    def amc_analyze_bin_log(
        self,
        path: str,
        allow_vehicle_mismatch: bool = False,
        detail: Literal["summary", "full"] = "summary",
        show_report_in_gui: bool = False,
    ) -> WireResult:
        """Analyze a local binary flight log and return subsystem availability and findings."""
        local = self._local(path)
        pipeline = self.context.window.analysis
        stat = pipeline.validate_path(local)
        inputs = self.context.window.analysis_inputs()
        vehicle_dir = self.context.window.vehicle_directory()
        analysis_id = uuid4().hex

        @cancellable_stages(self.context.check_request)
        def analyze() -> tuple[LogSummary, WireResult]:
            stages = current_stages()
            data = stages.run(pipeline.extract, str(local), self.context.cancellable_progress)
            doc = inputs.apm_doc
            if data.vehicle_type is None or data.firmware_version is None:
                raise McpRequestError(McpErrorCode.LOG_ANALYSIS_FAILED, "Missing vehicle or firmware identity.")
            try:
                validate_log_matches_vehicle(
                    data.vehicle_type, data.firmware_version, inputs.project_vehicle_type, inputs.project_firmware_version
                )
            except ValueError as exc:
                if not allow_vehicle_mismatch:
                    raise McpRequestError(McpErrorCode.LOG_MISMATCH, str(exc)) from exc
                doc = stages.run(
                    pipeline.load_metadata,
                    vehicle_dir,
                    data.vehicle_type,
                    ".".join(map(str, data.firmware_version)),
                )
            use_project_context = canonical_vehicle_type(data.vehicle_type) == canonical_vehicle_type(
                inputs.project_vehicle_type
            )
            summary = stages.run(
                pipeline.analyze,
                data,
                project_vehicle_type=inputs.project_vehicle_type,
                project_firmware_version=inputs.project_firmware_version,
                vehicle_components=inputs.vehicle_components if use_project_context else {},
                configuration_steps=inputs.configuration_steps if use_project_context else {},
                apm_doc=doc,
                validate_project=False,
            )
            return summary, stages.run(
                build_log_report,
                summary,
                LogIdentity(local, data.vehicle_type, data.firmware_version, analysis_id),
                detail=detail,
            )

        try:
            summary, result = self.context.run_worker(analyze)
        except (OSError, ValueError, SystemExit) as exc:
            if isinstance(exc, McpRequestError):
                raise
            raise McpRequestError(McpErrorCode.LOG_ANALYSIS_FAILED, str(exc)) from exc
        self.context.check_request()
        self.context.window.log_cache.update(path=local, stat=stat, summary=summary, analysis_id=analysis_id)
        if show_report_in_gui:
            self.context.window.show_report(summary)
        return result

    def amc_get_log_analysis_details(self, analysis_key: str, analysis_id: str, offset: int = 0) -> WireResult:
        """Pass the summary's analysis_id and a subsystem key. Continue with next_offset until it is null."""
        cache = self.context.window.log_cache
        if not cache:
            raise McpRequestError(McpErrorCode.FILE_NOT_FOUND, "Analyze a log first.")
        if analysis_id != cache["analysis_id"]:
            raise McpRequestError(
                McpErrorCode.LOG_ANALYSIS_FAILED, "The analysis is no longer current; analyze the log again."
            )
        backend_mcp_files.check_analyzed_log(cache["path"], cache["stat"])
        for result in cache["summary"].analysis_results:
            if result.subsystem_key == analysis_key:
                return build_detail_page(result, cache["path"], analysis_id, offset)
        raise McpRequestError(McpErrorCode.INVALID_VALUE, "Unknown analysis key.")


class EditorOperations(AmcMcpServices):
    """Run editor tools with the navigation and worker callbacks supplied by the active window."""

    navigate: Callable[[str], str]
    run_worker: Callable[[Callable[[], None]], None]
    progress: Callable[[int, int], None] | None = None
    check_worker_request: Callable[[], None] | None = None
    before_live_reconcile: Callable[[], None] | None = None

    def navigation_target(self, target: str, step: str | None, include_optional: bool) -> str:
        ed = self.editor
        files = ed.parameter_files()
        if target == "step":
            if step not in files or step is None:
                raise McpRequestError(McpErrorCode.STEP_NOT_FOUND, "Unknown configuration step.")
            return step
        if include_optional:
            index = files.index(ed.current_file) + (1 if target == "next" else -1)
            destination = files[index] if 0 <= index < len(files) else None
        else:
            adjacent = ed.get_next_non_optional_file if target == "next" else ed.get_previous_non_optional_file
            destination = adjacent(ed.current_file, self.gui_complexity)
        if destination is None:
            raise McpRequestError(
                McpErrorCode.AT_LAST_STEP if target == "next" else McpErrorCode.STEP_NOT_FOUND, "There is no adjacent step."
            )
        return destination

    def amc_navigate(
        self,
        expected_step: str,
        target: Literal["next", "previous", "step"],
        step: str | None = None,
        include_optional: bool = False,
    ) -> Result:
        """Navigate through the normal AMC workflow. Look at AMC for save or workflow dialogs."""
        self.check_step(expected_step)
        destination = self.navigation_target(target, step, include_optional)
        actual = self.navigate(destination)
        return {
            "ok": True,
            "previous_step": expected_step,
            "current_step": actual,
            "requested_step": destination,
            "jumped": destination != actual,
            "saved_changes": None,
            "step": self.amc_get_current_step(include_parameter_docs=False),
        }

    def amc_get_fc_parameters(
        self,
        names: list[str] | None = None,
        patterns: list[str] | None = None,
        current_step: bool = False,
        source: Literal["cache", "live"] = "cache",
        include_docs: bool = False,
    ) -> Result:
        """Read cached or live controller values. Live reads report unanswered names in missing."""
        result = self.cached_fc_parameters(names, patterns, current_step, include_docs)
        if source == "cache":
            return result
        ed = self.editor
        if not ed.is_fc_link_connected:
            raise McpRequestError(McpErrorCode.FC_NOT_CONNECTED, "The controller link is disconnected.")
        requested = bounded(result["parameters"], 50)

        values: dict[str, float | None] = {}

        def fetch_values() -> None:
            fetch = ed.flight_controller.fetch_param
            for index, name in enumerate(requested, start=1):
                if self.check_worker_request is not None:
                    self.check_worker_request()
                try:
                    values[name] = fetch(name, timeout=5)
                except TimeoutError:
                    values[name] = None
                if self.progress:
                    self.progress(index, len(requested))

        value: float | None
        try:
            self.run_worker(fetch_values)
        finally:
            if self.before_live_reconcile is not None:
                self.before_live_reconcile()
            # The controller caches replies as they arrive. Reconcile rows on the GUI thread even if the batch failed.
            received = {name: value for name, value in values.items() if value is not None}
            ed.fc_parameters.update(received)
            # Downloads and reconnects can refresh the cache without recalculating the step.
            if received:
                result["step_errors"], result["step_infos"] = ed.rebuild_current_step_parameters()
        for name, value in values.items():
            result["parameters"][name].update(
                value=value, text=self._value_text(name, value), in_current_step=name in ed.current_step_parameters
            )
        result["missing"] = [n for n, v in values.items() if v is None]
        return result
