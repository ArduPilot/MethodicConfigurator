"""
Implement MCP file transfers and flight-log analysis.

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
from tempfile import NamedTemporaryFile, TemporaryDirectory
from typing import TYPE_CHECKING, Any, Literal, Protocol, TypeVar

from ardupilot_methodic_configurator import _
from ardupilot_methodic_configurator.backend_bin_log import extract_log
from ardupilot_methodic_configurator.backend_flightcontroller_files import (
    LastLogDownloadResult,
    is_safe_local_entry_name,
    normalize_remote_path,
)
from ardupilot_methodic_configurator.data_model_local_path_policy import allowed_local_path
from ardupilot_methodic_configurator.data_model_mcp_dto import McpErrorCode, McpRequestError, to_jsonable
from ardupilot_methodic_configurator.log_analysis.backend_data_sources import load_apm_pdef
from ardupilot_methodic_configurator.log_analysis.backend_log_analysis import analyze_log_data
from ardupilot_methodic_configurator.log_analysis.data_model_log_analysis import LogSummary, validate_log_matches_vehicle
from ardupilot_methodic_configurator.log_analysis.data_model_log_report_json import summary_to_dict

if TYPE_CHECKING:
    from ardupilot_methodic_configurator.backend_flightcontroller_files import FlightControllerLogFile
    from ardupilot_methodic_configurator.data_model_parameter_editor import ParameterEditor

T = TypeVar("T")
Result = dict[str, Any]
MAX_LOG_SIZE_BYTES = 2 * 1024**3


class RunWorker(Protocol):  # pylint: disable=too-few-public-methods
    """Run an operation outside Tk and return the result on the caller's thread."""

    def __call__(self, work: Callable[[], T]) -> T: ...


class AmcMcpOperations:  # pylint: disable=too-many-instance-attributes
    """Handle tool requests against the current project and optional controller."""

    def __init__(  # pylint: disable=too-many-arguments
        self,
        editor: "ParameterEditor",
        *,
        confirm: Callable[[str], None],
        run_worker: RunWorker,
        check_request: Callable[[], None],
        progress: Callable[[int, int], None] | None,
        allowed_dirs: list[str],
        log_cache: Result,
        show_report: Callable[[LogSummary], object],
    ) -> None:
        self.editor = editor
        self.confirm = confirm
        self.run_worker = run_worker
        self.check_request = check_request
        self.progress = progress
        self.allowed_dirs = allowed_dirs
        self.log_cache = log_cache
        self.show_report = show_report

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
            self.check_request()
            return operation()

        result = self.run_worker(transfer)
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
        files = self.run_worker(partial(self._list_remote_files, path))
        return {"ok": True, "entries": to_jsonable(files[:1000]), "truncated": len(files) > 1000}

    def amc_ftp_mkdir(self, remote_dir: str) -> Result:
        """Create a controller directory after confirmation in AMC."""
        path = self._remote(remote_dir)
        self.confirm(f"{_('New remote directory')}\n\n{path}")
        self._transfer(partial(self.editor.make_remote_directory, path))
        return {"ok": True, "remote_path": path}

    def amc_ftp_delete(self, remote_path: str, is_directory: bool = False) -> Result:
        """Delete a file or empty directory after confirmation in AMC. Deletion is non-recursive."""
        path = self._remote(remote_path)
        entry_type = _("Directory") if is_directory else _("File")
        self.confirm(f"{_('Delete remote entries?')}\n\n{entry_type}\n{path}")
        self._transfer(partial(self.editor.delete_remote_path, path, is_directory))
        return {"ok": True, "remote_path": path}

    def amc_ftp_rename(self, remote_path: str, new_remote_path: str) -> Result:
        """Rename one remote entry within its directory after confirmation in AMC."""
        old, new = self._remote(remote_path), self._remote(new_remote_path)
        if PurePosixPath(old).parent != PurePosixPath(new).parent:
            raise McpRequestError(McpErrorCode.PATH_NOT_ALLOWED, "Rename within one directory.")
        self.confirm(f"{_('Rename remote entry')}\n\n{old} → {new}")
        self._transfer(partial(self.editor.rename_remote_path, old, new))
        return {"ok": True, "remote_path": new}

    def amc_ftp_verify(self, local_path: str, remote_path: str) -> Result:
        """Compare a local file with the controller file's CRC."""
        local, remote = self._local(local_path), self._remote(remote_path)
        if not local.is_file():
            raise McpRequestError(McpErrorCode.FILE_NOT_FOUND, "Local file is missing.")
        return {
            "ok": True,
            "verified": self.run_worker(partial(self.editor.verify_remote_file, remote, str(local))),
        }

    def amc_ftp_upload(self, local_path: str, remote_path: str, overwrite: bool = False) -> Result:
        """Upload a local file to the controller after confirmation in AMC."""
        local, remote = self._local(local_path), self._remote(remote_path)
        if not local.is_file():
            raise McpRequestError(McpErrorCode.FILE_NOT_FOUND, "Local file is missing.")
        message = f"{_('Upload file to FC')}\n\n{local} → {remote}"
        if overwrite:
            message += f"\n\n{_('Uploading may overwrite remote files. Continue?')}"
        self.confirm(message)

        def transfer() -> Result:
            target = PurePosixPath(remote)
            files = self._list_remote_files(str(target.parent))
            # The controller may use a case-insensitive filesystem.
            target_name = target.name.casefold()
            if any(f.name.casefold() == target_name and (f.is_directory or not overwrite) for f in files):
                raise McpRequestError(McpErrorCode.REMOTE_ERROR, "Destination already exists.")
            self.check_request()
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
        remote_paths: list[str],
        local_dir: str = "logs",
        overwrite: bool = False,
        verify_crc: bool = True,
    ) -> Result:
        """Download remote files into an allowed directory. Existing files require explicit overwrite."""
        root = self._local(local_dir)
        if not 1 <= len(remote_paths) <= 50:
            raise McpRequestError(McpErrorCode.INVALID_VALUE, "Provide between 1 and 50 remote paths.")
        paths = [self._remote(p) for p in remote_paths]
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
                self.confirm(f"{_('Overwrite existing local entries?')}\n\n{destination}")
            plan.append((remote, destination, replace))

        destinations = [destination for _, destination, _ in plan]
        if len(set(destinations)) != len(destinations):
            raise McpRequestError(McpErrorCode.PATH_NOT_ALLOWED, "Multiple downloads have the same local filename.")

        def transfer() -> Result:
            root.mkdir(parents=True, exist_ok=True)
            files = []
            for remote, destination, replace in plan:
                self.check_request()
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

    def _download_one(self, remote: str, destination: Path, *, replace: bool, verify_crc: bool) -> Result:
        with NamedTemporaryFile(dir=destination.parent, delete=False) as temp:
            tmp = Path(temp.name)
        try:
            if not self.editor.download_remote_file(remote, str(tmp), self.progress):
                raise McpRequestError(McpErrorCode.REMOTE_ERROR, "Download failed.")
            self.check_request()
            verified = self.editor.verify_remote_file(remote, str(tmp)) if verify_crc else None
            if verified is False:
                raise McpRequestError(McpErrorCode.REMOTE_ERROR, "Downloaded CRC mismatch.")
            size = tmp.stat().st_size
            self.check_request()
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

    def amc_ftp_download_last_log(self, local_dir: str = "logs") -> Result:
        """Download the most recent flight log using a new local filename."""
        self._remote("/", root=True)
        directory = self._local(local_dir)

        def transfer() -> Result:
            directory.mkdir(parents=True, exist_ok=True)
            with NamedTemporaryFile(prefix="flight-", suffix=".bin", dir=directory, delete=False) as temp:
                path = Path(temp.name)
            try:
                outcome = self.editor.download_last_flight_log(str(path), self.progress)
                self.check_request()
                if outcome != LastLogDownloadResult.SUCCESS:
                    raise McpRequestError(McpErrorCode.REMOTE_ERROR, "Last flight log could not be downloaded.")
            except BaseException:
                path.unlink(missing_ok=True)
                raise
            return {"ok": True, "local_path": str(path)}

        return self._transfer(transfer)

    def _limit_log_report(self, result: Result) -> Result:
        if len(json.dumps(result)) > 500_000:
            result["truncated"] = True
            result.pop("hardware", None)
            result.pop("related_parameter_values", None)
            for entry in result["analysis"]:
                entry["outcomes"] = entry["outcomes"][:5]
            result["suggested_parameter_changes"] = result["suggested_parameter_changes"][:100]
            # Prefer retaining a few entries from each section to dropping an entire subsystem.
            while len(json.dumps(result)) > 500_000:
                self.check_request()
                sections = [v for v in result.values() if isinstance(v, list) and v]
                if not sections:
                    result = {"ok": True, "log": result["log"], "truncated": True}
                    break
                largest = max(sections, key=lambda section: len(json.dumps(section)))
                del largest[len(largest) // 2 :]
        return result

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
        if local.suffix.lower() != ".bin" or stat.st_size > MAX_LOG_SIZE_BYTES:
            raise McpRequestError(McpErrorCode.PATH_NOT_ALLOWED, f"Expected a .bin log of at most {MAX_LOG_SIZE_BYTES} bytes.")
        inputs = self.editor.get_log_analysis_context_inputs()
        vehicle_dir = self.editor.get_vehicle_directory()

        def progress(current: int, total: int) -> None:
            self.check_request()
            if self.progress is not None:
                self.progress(current, total)

        def analyze() -> tuple[LogSummary, Result]:
            self.check_request()
            data = extract_log(str(local), progress)
            self.check_request()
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
                with TemporaryDirectory(dir=vehicle_dir or None) as temp_dir:
                    self.check_request()
                    doc = load_apm_pdef(
                        temp_dir,
                        data.vehicle_type,
                        ".".join(map(str, data.firmware_version)),
                        check_cancelled=self.check_request,
                    )
            self.check_request()
            summary = analyze_log_data(
                data,
                project_vehicle_type=inputs.project_vehicle_type,
                project_firmware_version=inputs.project_firmware_version,
                vehicle_components=inputs.vehicle_components,
                configuration_steps=inputs.configuration_steps,
                apm_doc=doc,
                validate_project=False,
                check_cancelled=self.check_request,
            )
            self.check_request()
            result = summary_to_dict(summary, detail=detail)
            result["log"].update(
                path=str(local), vehicle_type=data.vehicle_type, firmware_version=".".join(map(str, data.firmware_version))
            )
            result["ok"] = True
            return summary, self._limit_log_report(result)

        try:
            summary, result = self.run_worker(analyze)
        except (OSError, ValueError, SystemExit) as exc:
            if isinstance(exc, McpRequestError):
                raise
            raise McpRequestError(McpErrorCode.LOG_ANALYSIS_FAILED, str(exc)) from exc
        self.check_request()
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
