"""
Coordinate MCP navigation, file transfers and log analysis with the active editor.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

import json
import os
from collections.abc import Callable
from functools import partial
from pathlib import Path, PurePosixPath
from shutil import copyfileobj
from tempfile import NamedTemporaryFile
from typing import TYPE_CHECKING, Literal, Protocol, TypeVar

from ardupilot_methodic_configurator import _
from ardupilot_methodic_configurator.backend_flightcontroller_files import (
    LastLogDownloadResult,
    is_safe_local_entry_name,
    normalize_remote_path,
)
from ardupilot_methodic_configurator.data_model_local_path_policy import allowed_local_path
from ardupilot_methodic_configurator.data_model_mcp_dto import McpErrorCode, McpRequestError, to_jsonable
from ardupilot_methodic_configurator.data_model_mcp_services import AmcMcpServices, Result, bounded
from ardupilot_methodic_configurator.log_analysis.data_model_log_analysis import LogSummary, validate_log_matches_vehicle
from ardupilot_methodic_configurator.log_analysis.data_model_log_report_json import summary_to_dict

if TYPE_CHECKING:
    from ardupilot_methodic_configurator.backend_flightcontroller_files import FlightControllerLogFile

T = TypeVar("T")


class RunWorker(Protocol):  # pylint: disable=too-few-public-methods
    """Run an operation outside Tk and return the result on the caller's thread."""

    def __call__(self, work: Callable[[], T], *, uses_controller: bool) -> T: ...


class AmcMcpOperations(AmcMcpServices):
    """The bridge supplies worker scheduling, dialogs and navigation on bind."""

    max_log_size_bytes = 2 * 1024**3
    progress: Callable[[int, int], None] | None = None
    check_worker_request: Callable[[], None] | None = None
    before_live_reconcile: Callable[[], None] | None = None
    run_worker: RunWorker
    navigate: Callable[[str], str]
    show_report: Callable
    extract_log: Callable
    analyze_log: Callable
    load_doc: Callable
    allowed_dirs: list[str]
    log_cache: dict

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
                self._check_worker_request()
                try:
                    values[name] = fetch(name, timeout=5)
                except TimeoutError:
                    values[name] = None
                if self.progress:
                    self.progress(index, len(requested))

        value: float | None
        try:
            self.run_worker(fetch_values, uses_controller=True)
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

    def _local(self, path: str) -> Path:
        return allowed_local_path(path, self.editor.get_vehicle_directory(), self.allowed_dirs)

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
            self._check_worker_request()
            return operation()

        result = self.run_worker(transfer, uses_controller=True)
        if result is None or result is False:
            raise McpRequestError(McpErrorCode.REMOTE_ERROR, "The flight controller did not acknowledge the operation.")
        return result

    def _list_remote_files(self, directory: str) -> list["FlightControllerLogFile"]:
        try:
            files = self.editor.get_remote_files(directory)
        except FileNotFoundError as exc:
            raise McpRequestError(
                McpErrorCode.FILE_NOT_FOUND, "Remote directory does not exist.", remote_dir=directory
            ) from exc
        if files is None:
            raise McpRequestError(McpErrorCode.REMOTE_ERROR, "Directory listing failed.", remote_dir=directory)
        return files

    def amc_ftp_list(self, remote_dir: str = "/") -> Result:
        """List a remote directory on the connected controller."""
        path = self._remote(remote_dir, root=True)
        files = self.run_worker(partial(self._list_remote_files, path), uses_controller=True)
        return {"ok": True, "entries": to_jsonable(files[:1000]), "truncated": len(files) > 1000}

    def amc_ftp_mkdir(self, expected_step: str, remote_dir: str) -> Result:
        """Create a controller directory after confirmation in AMC."""
        self.check_step(expected_step)
        path = self._remote(remote_dir)
        self.confirm("ftp_mkdir", f"{_('New remote directory')}\n\n{path}")
        self._transfer(partial(self.editor.make_remote_directory, path))
        return {"ok": True, "remote_path": path}

    def amc_ftp_delete(self, expected_step: str, remote_path: str, is_directory: bool = False) -> Result:
        """Delete a file or empty directory after confirmation in AMC. Deletion is non-recursive."""
        self.check_step(expected_step)
        path = self._remote(remote_path)
        entry_type = _("Directory") if is_directory else _("File")
        self.confirm("ftp_delete", f"{_('Delete remote entries?')}\n\n{entry_type}\n{path}")
        self._transfer(partial(self.editor.delete_remote_path, path, is_directory))
        return {"ok": True, "remote_path": path}

    def amc_ftp_rename(self, expected_step: str, remote_path: str, new_remote_path: str) -> Result:
        """Rename one remote entry within its directory after confirmation in AMC."""
        self.check_step(expected_step)
        old, new = self._remote(remote_path), self._remote(new_remote_path)
        if PurePosixPath(old).parent != PurePosixPath(new).parent:
            raise McpRequestError(McpErrorCode.PATH_NOT_ALLOWED, "Rename within one directory.")
        self.confirm("ftp_rename", f"{_('Rename remote entry')}\n\n{old} → {new}")
        self._transfer(partial(self.editor.rename_remote_path, old, new))
        return {"ok": True, "remote_path": new}

    def amc_ftp_verify(self, local_path: str, remote_path: str) -> Result:
        """Compare a local file with the controller file's CRC."""
        local, remote = self._local(local_path), self._remote(remote_path)
        if not local.is_file():
            raise McpRequestError(McpErrorCode.FILE_NOT_FOUND, "Local file is missing.")
        return {
            "ok": True,
            "verified": self.run_worker(partial(self.editor.verify_remote_file, remote, str(local)), uses_controller=True),
        }

    def amc_ftp_upload(self, expected_step: str, local_path: str, remote_path: str, overwrite: bool = False) -> Result:
        """Upload a local file to the controller after confirmation in AMC."""
        self.check_step(expected_step)
        local, remote = self._local(local_path), self._remote(remote_path)
        if not local.is_file():
            raise McpRequestError(McpErrorCode.FILE_NOT_FOUND, "Local file is missing.")
        message = f"{_('Upload file to FC')}\n\n{local} → {remote}"
        if overwrite:
            message += f"\n\n{_('Uploading may overwrite remote files. Continue?')}"
        self.confirm("ftp_upload", message)

        def transfer() -> Result:
            target = PurePosixPath(remote)
            files = self._list_remote_files(str(target.parent))
            # The controller may use a case-insensitive filesystem.
            target_name = target.name.casefold()
            if any(f.name.casefold() == target_name and (f.is_directory or not overwrite) for f in files):
                raise McpRequestError(McpErrorCode.REMOTE_ERROR, "Destination already exists.")
            self._check_worker_request()
            if not self.editor.upload_file_to_fc(str(local), remote, self.progress):
                raise McpRequestError(McpErrorCode.REMOTE_ERROR, "Upload failed.")
            verified = self.editor.verify_remote_file(remote, str(local))
            if verified is False:
                raise McpRequestError(
                    McpErrorCode.REMOTE_ERROR,
                    "The file was uploaded, but CRC verification failed.",
                    remote_path=remote,
                    uploaded=True,
                    verified=False,
                )
            return {"ok": True, "remote_path": remote, "verified": verified}

        return self._transfer(transfer)

    def amc_ftp_download(
        self,
        expected_step: str,
        remote_paths: list[str],
        local_dir: str = "logs",
        overwrite: bool = False,
        verify_crc: bool = True,
    ) -> Result:
        """Download remote files into an allowed directory. Existing files require explicit overwrite."""
        self.check_step(expected_step)
        root = self._local(local_dir)
        paths = [self._remote(p) for p in bounded(remote_paths, 50)]
        plan = []
        for remote in paths:
            name = PurePosixPath(remote).name
            if not is_safe_local_entry_name(name):
                raise McpRequestError(McpErrorCode.PATH_NOT_ALLOWED, "Unsafe local filename.")
            destination = self._local(str(root / name))
            replace = destination.exists()
            if replace:
                if not overwrite or not destination.is_file():
                    raise McpRequestError(McpErrorCode.PATH_NOT_ALLOWED, "Destination already exists.")
                self.confirm("overwrite", f"{_('Overwrite existing local entries?')}\n\n{destination}")
            plan.append((remote, destination, replace))

        destinations = [destination for _, destination, _ in plan]
        if len(set(destinations)) != len(destinations):
            raise McpRequestError(McpErrorCode.PATH_NOT_ALLOWED, "Multiple downloads have the same local filename.")

        def transfer() -> Result:
            root.mkdir(parents=True, exist_ok=True)
            files = []
            for remote, destination, replace in plan:
                self._check_worker_request()
                try:
                    file = self._download_one(remote, destination, replace=replace, verify_crc=verify_crc)
                except (McpRequestError, OSError) as exc:
                    if isinstance(exc, McpRequestError) and exc.result["code"] == McpErrorCode.TIMEOUT:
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
                return {
                    "ok": False,
                    "code": McpErrorCode.REMOTE_ERROR,
                    "message": "One or more downloads failed.",
                    "details": {},
                    "files": files,
                }
            return {"ok": True, "files": files}

        return self._transfer(transfer)

    def _check_worker_request(self) -> None:
        if self.check_worker_request is not None:
            self.check_worker_request()

    def _download_one(self, remote: str, destination: Path, *, replace: bool, verify_crc: bool) -> Result:
        with NamedTemporaryFile(dir=destination.parent, delete=False) as temp:
            tmp = Path(temp.name)
        try:
            if not self.editor.download_remote_file(remote, str(tmp), self.progress):
                raise McpRequestError(McpErrorCode.REMOTE_ERROR, "Download failed.")
            self._check_worker_request()
            verified = self.editor.verify_remote_file(remote, str(tmp)) if verify_crc else None
            if verified is False:
                raise McpRequestError(McpErrorCode.REMOTE_ERROR, "Downloaded CRC mismatch.")
            size = tmp.stat().st_size
            self._check_worker_request()
            if replace:
                tmp.replace(destination)
            else:
                self._publish_new_download(tmp, destination)
            return {
                "remote_path": remote,
                "local_path": str(destination),
                "size_bytes": size,
                "verified": verified,
                "status": "downloaded",
                "message": "",
            }
        finally:
            tmp.unlink(missing_ok=True)

    @staticmethod
    def _publish_new_download(source: Path, destination: Path) -> None:
        """Publish the verified download without overwriting a file created during transfer."""
        try:
            os.link(source, destination)
        except FileExistsError:
            raise
        except OSError:
            # Some filesystems (including exFAT) support exclusive creation but lack hard links.
            with source.open("rb") as downloaded:
                descriptor = os.open(destination, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
                try:
                    with os.fdopen(descriptor, "wb") as output:
                        copyfileobj(downloaded, output)
                except BaseException:
                    destination.unlink(missing_ok=True)
                    raise

    def amc_ftp_download_last_log(self, expected_step: str, local_dir: str = "logs") -> Result:
        """Download the most recent flight log using a new local filename."""
        self.check_step(expected_step)
        self._remote("/", root=True)
        directory = self._local(local_dir)

        def transfer() -> Result:
            directory.mkdir(parents=True, exist_ok=True)
            with NamedTemporaryFile(prefix="flight-", suffix=".bin", dir=directory, delete=False) as temp:
                path = Path(temp.name)
            try:
                outcome = self.editor.download_last_flight_log(str(path), self.progress)
                self._check_worker_request()
                if outcome != LastLogDownloadResult.SUCCESS:
                    raise McpRequestError(McpErrorCode.REMOTE_ERROR, "Last flight log could not be downloaded.")
            except BaseException:
                path.unlink(missing_ok=True)
                raise
            return {"ok": True, "local_path": str(path)}

        return self._transfer(transfer)

    def amc_analyze_bin_log(
        self,
        path: str,
        allow_vehicle_mismatch: bool = False,
        detail: Literal["summary", "full"] = "summary",
        show_report_in_gui: bool = False,
    ) -> Result:
        """Analyze a local binary flight log and return subsystem availability and findings."""
        local = self._local(path)
        if not local.is_file():
            raise McpRequestError(McpErrorCode.FILE_NOT_FOUND, "Log does not exist.")
        stat = local.stat()
        if local.suffix.lower() != ".bin" or stat.st_size > self.max_log_size_bytes:
            raise McpRequestError(
                McpErrorCode.PATH_NOT_ALLOWED, f"Expected a .bin log of at most {self.max_log_size_bytes} bytes."
            )
        inputs = self.editor.get_log_analysis_context_inputs()
        vehicle_dir = self.editor.get_vehicle_directory()

        def analyze() -> tuple[LogSummary, Result]:
            data = self.extract_log(str(local), self.progress)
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
                doc = self.load_doc(vehicle_dir, data.vehicle_type, ".".join(map(str, data.firmware_version)))
            summary = self.analyze_log(
                data,
                project_vehicle_type=inputs.project_vehicle_type,
                project_firmware_version=inputs.project_firmware_version,
                vehicle_components=inputs.vehicle_components,
                configuration_steps=inputs.configuration_steps,
                apm_doc=doc,
                validate_project=False,
            )
            result = summary_to_dict(summary, detail=detail)
            result["log"].update(
                path=str(local), vehicle_type=data.vehicle_type, firmware_version=".".join(map(str, data.firmware_version))
            )
            result["ok"] = True
            if len(json.dumps(result)) > 500_000:
                result["truncated"] = True
                result.pop("hardware", None)
                result.pop("related_parameter_values", None)
                for entry in result["analysis"]:
                    entry["outcomes"] = entry["outcomes"][:5]
                result["suggested_parameter_changes"] = result["suggested_parameter_changes"][:100]
                # Prefer retaining a few entries from each section to dropping an entire subsystem.
                while len(json.dumps(result)) > 500_000:
                    sections = [v for v in result.values() if isinstance(v, list) and v]
                    if not sections:
                        result = {"ok": True, "log": result["log"], "truncated": True}
                        break
                    largest = max(sections, key=lambda section: len(json.dumps(section)))
                    del largest[len(largest) // 2 :]
            return summary, result

        try:
            summary, result = self.run_worker(analyze, uses_controller=False)
        except (OSError, ValueError, SystemExit) as exc:
            if isinstance(exc, McpRequestError):
                raise
            raise McpRequestError(McpErrorCode.LOG_ANALYSIS_FAILED, str(exc)) from exc
        if self._check_request is not None:
            self._check_request()
        self.log_cache.update(path=local, mtime=stat.st_mtime_ns, size=stat.st_size, summary=summary)
        if show_report_in_gui:
            self.show_report(summary)
        return result

    def amc_get_log_analysis_details(self, analysis_key: str) -> Result:
        """Read full outcomes from the most recent analysis of the current log file."""
        if not self.log_cache:
            raise McpRequestError(McpErrorCode.FILE_NOT_FOUND, "Analyze a log first.")
        try:
            stat = self.log_cache["path"].stat()
        except FileNotFoundError as exc:
            raise McpRequestError(McpErrorCode.FILE_NOT_FOUND, "The analyzed log no longer exists.") from exc
        if (stat.st_mtime_ns, stat.st_size) != (self.log_cache["mtime"], self.log_cache["size"]):
            raise McpRequestError(McpErrorCode.LOG_ANALYSIS_FAILED, "Log changed; analyze it again.")
        for result in self.log_cache["summary"].analysis_results:
            if result.subsystem_key == analysis_key:
                return {"ok": True, "analysis": to_jsonable(result)}
        raise McpRequestError(McpErrorCode.INVALID_VALUE, "Unknown analysis key.")
