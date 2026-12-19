"""
Implement MCP file transfers and flight-log analysis.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

from collections.abc import Callable
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any, Protocol, TypeVar

from ardupilot_methodic_configurator.backend_flightcontroller_files import (
    normalize_remote_path,
)
from ardupilot_methodic_configurator.data_model_local_path_policy import LocalPathPolicy
from ardupilot_methodic_configurator.data_model_mcp_dto import McpErrorCode, McpRequestError, WireResult
from ardupilot_methodic_configurator.log_analysis.data_model_log_analysis import LogSummary

if TYPE_CHECKING:
    from ardupilot_methodic_configurator.backend_flightcontroller_files import FlightControllerLogFile
    from ardupilot_methodic_configurator.data_model_parameter_editor import LogAnalysisInputs, ParameterEditor

T = TypeVar("T")


class RunWorker(Protocol):  # pylint: disable=too-few-public-methods
    """Run an operation outside Tk and return the result on the caller's thread."""

    def __call__(self, work: Callable[[], T]) -> T: ...


@dataclass(frozen=True, slots=True)
class WindowContext:
    """Capabilities and analysis cache shared only while this project window is bound."""

    vehicle_directory: Callable[[], str]
    analysis_inputs: Callable[[], "LogAnalysisInputs"]
    editor: "ParameterEditor | None" = None
    paths: LocalPathPolicy = field(default_factory=LocalPathPolicy)
    show_report: Callable[[LogSummary], object] = lambda _summary: None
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

    def amc_ftp_list(self, remote_dir: str = "/") -> WireResult:
        """List a remote directory on the connected controller."""
        path = self._remote(remote_dir, root=True)
        files = self.context.run_worker(partial(self._list_remote_files, path))
        return WireResult.success(entries=files[:1000], truncated=len(files) > 1000)
