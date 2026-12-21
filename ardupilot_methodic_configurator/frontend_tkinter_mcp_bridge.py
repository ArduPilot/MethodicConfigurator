"""
Dispatch file transfer and log analysis MCP requests through Tk.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

import asyncio
import logging
import threading
import tkinter as tk
from collections.abc import Callable, Generator, Mapping
from concurrent.futures import Future
from contextlib import AbstractContextManager, ExitStack, contextmanager, nullcontext, suppress
from dataclasses import dataclass, field
from functools import partial
from queue import Empty, Full, Queue
from time import monotonic
from typing import TYPE_CHECKING, Any, Generic, TypeVar

from ardupilot_methodic_configurator import _
from ardupilot_methodic_configurator.backend_filesystem_program_settings import ProgramSettings
from ardupilot_methodic_configurator.backend_mcp_server import AmcMcpServer
from ardupilot_methodic_configurator.data_model_local_path_policy import LocalPathPolicy
from ardupilot_methodic_configurator.data_model_mcp_dto import McpErrorCode, McpRequestError, WireResult
from ardupilot_methodic_configurator.data_model_mcp_operations import AmcMcpOperations, OperationContext, T, WindowContext
from ardupilot_methodic_configurator.data_model_mcp_tool_policy import FileTarget, Tool, ToolKind
from ardupilot_methodic_configurator.data_model_parameter_editor import LogAnalysisInputs
from ardupilot_methodic_configurator.frontend_tkinter_base_window import ask_yesno_popup

if TYPE_CHECKING:
    from argparse import Namespace

    from ardupilot_methodic_configurator.backend_filesystem import LocalFilesystem
    from ardupilot_methodic_configurator.data_model_parameter_editor import ParameterEditor
    from ardupilot_methodic_configurator.frontend_tkinter_base_window import BaseWindow
    from ardupilot_methodic_configurator.log_analysis.data_model_log_analysis import LogSummary


Reservation = Callable[[], AbstractContextManager[bool]]
Window = TypeVar("Window", bound="BaseWindow")
BindWindow = Callable[[Window, Callable[[], WindowContext]], AbstractContextManager[None]]


def editor_context(
    editor: "ParameterEditor", show_report: Callable[["LogSummary"], object] = lambda _summary: None
) -> WindowContext:
    """Expose the current project and controller to the editor or standalone browser."""
    return WindowContext(
        vehicle_directory=editor.get_vehicle_directory,
        analysis_inputs=editor.get_log_analysis_context_inputs,
        editor=editor,
        paths=LocalPathPolicy.for_window(ProgramSettings.mcp_allowed_log_dirs()),
        show_report=show_report,
    )


def report_context(
    filesystem: "LocalFilesystem", selected_log: str, show_report: Callable[["LogSummary"], object]
) -> WindowContext:
    """Expose the standalone report's project and selected file without a controller."""
    return WindowContext(
        vehicle_directory=lambda: filesystem.vehicle_dir,
        analysis_inputs=partial(LogAnalysisInputs.from_filesystem, filesystem),
        paths=LocalPathPolicy.for_window(ProgramSettings.mcp_allowed_log_dirs(), selected_log),
        show_report=show_report,
    )


@dataclass
class Request:
    """A tool call waiting for or running on the Tk thread."""

    tool: Tool
    arguments: dict[str, Any]
    deadline: float
    progress: Callable[[int, int], None]
    result: Future[WireResult] = field(default_factory=Future)
    cancelled: threading.Event = field(default_factory=threading.Event)

    def check_deadline(self) -> None:
        """Abort an expired request before any further side effects."""
        if self.cancelled.is_set() or monotonic() >= self.deadline:
            raise McpRequestError(McpErrorCode.TIMEOUT, "The request expired.")


class TkMcpBridge:
    """Serve one active window and run its MCP requests one at a time."""

    def __init__(self) -> None:
        self._queue: Queue[Request] = Queue(maxsize=32)
        self._lock = threading.Lock()
        self._bound = False
        self._after = ""

    @contextmanager
    def bind(
        self,
        root: tk.Tk | tk.Toplevel,
        window: WindowContext,
        reservations: Mapping[ToolKind, Reservation],
        *,
        refresh_files: Mapping[FileTarget, Callable[[], None]] | None = None,
    ) -> Generator[None, None, None]:
        """Associate requests with this window for the lifetime of its event loop."""

        def dispatch(request: Request) -> WireResult:
            request.check_deadline()
            policy = request.tool.policy
            with ExitStack() as after_release, reservations[policy.kind]() as available:
                if not available:
                    raise McpRequestError(McpErrorCode.BUSY, "The window is performing another operation.")

                def run_worker(work: Callable[[], T]) -> T:
                    # A transfer may change files before failing. Relist after unlocking, even on errors.
                    if refresh_files is not None and policy.writes is not None:
                        after_release.callback(self._refresh_file_panel, refresh_files, policy.writes)
                    return self._run_worker(root, work)

                context = OperationContext(
                    window=window,
                    ask_user=partial(ask_yesno_popup, _("MCP file operation")),
                    run_worker=run_worker,
                    check_request=request.check_deadline,
                    notify_progress=request.progress,
                )
                return request.tool.invoke(AmcMcpOperations(context), request.arguments)

        self._after = root.after(40, partial(self._poll, root, dispatch))
        with self._lock:
            self._bound = True
        try:
            yield
        finally:
            with self._lock:
                self._bound = False
                while not self._queue.empty():
                    pending = self._queue.get_nowait().result
                    if pending.set_running_or_notify_cancel():
                        pending.set_exception(McpRequestError(McpErrorCode.NO_ACTIVE_EDITOR, "The AMC window closed."))
            with suppress(tk.TclError):
                root.after_cancel(self._after)

    @staticmethod
    def _refresh_file_panel(refresh_files: Mapping[FileTarget, Callable[[], None]], target: FileTarget) -> None:
        try:
            refresh_files[target]()
        except Exception:  # pylint: disable=broad-exception-caught
            logging.exception("Could not refresh the %s file panel after an MCP transfer.", target)

    def _poll(self, root: tk.Tk | tk.Toplevel, dispatch: Callable[[Request], WireResult]) -> None:
        try:
            request = self._queue.get_nowait()
        except Empty:
            pass
        else:
            if request.result.set_running_or_notify_cancel():
                try:
                    result = dispatch(request)
                except Exception as exc:  # pylint: disable=broad-exception-caught
                    result = WireResult.from_exception(request.tool.name, exc)
                # Only detached data may cross threads. Tracebacks retain Tk objects.
                request.result.set_result(result)
        self._after = root.after(40, partial(self._poll, root, dispatch))

    async def call(self, tool: Tool, arguments: dict[str, Any], progress: Callable[[int, int], None]) -> WireResult:
        """Wait for a Tk request and propagate client cancellation to its worker."""
        timeout = tool.policy.timeout_seconds
        request = Request(tool, arguments, monotonic() + timeout, progress)
        with self._lock:
            if not self._bound:
                raise McpRequestError(McpErrorCode.NO_ACTIVE_EDITOR, "The AMC window is unavailable.")
            try:
                self._queue.put_nowait(request)
            except Full as exc:
                raise McpRequestError(McpErrorCode.BUSY, "The request queue is full.") from exc

        try:
            return await asyncio.wait_for(asyncio.wrap_future(request.result), timeout)
        except asyncio.CancelledError:
            request.cancelled.set()
            raise
        except TimeoutError as exc:
            request.cancelled.set()
            raise McpRequestError(McpErrorCode.TIMEOUT, "AMC did not respond in time.") from exc

    @staticmethod
    def _run_worker(root: tk.Tk | tk.Toplevel, work: Callable[[], T]) -> T:
        """Wait for worker completion while Tk continues to process events."""
        future: Future[T] = Future()
        done = tk.BooleanVar(master=root, value=False)

        def run(worker_future: Future[T]) -> None:
            try:
                worker_future.set_result(work())
            except BaseException as exc:  # pylint: disable=broad-exception-caught
                # The worker must settle the future even when a library raises SystemExit.
                worker_future.set_exception(exc)
            finally:
                del worker_future

        threading.Thread(target=run, args=(future,), name="AMC MCP operation", daemon=True).start()
        root.after(10, TkMcpBridge._poll_worker, root, future, done)
        root.wait_variable(done)
        # A worker exception can retain this frame until GC runs on a non-Tk thread.
        del done
        try:
            return future.result()
        finally:
            del future

    @staticmethod
    def _poll_worker(root: tk.Tk | tk.Toplevel, future: Future[T], done: tk.BooleanVar) -> None:
        # A self-referencing closure would leave Tk variables for cyclic GC on an arbitrary thread.
        if future.done():
            done.set(True)
        else:
            root.after(40, TkMcpBridge._poll_worker, root, future, done)


def unbound_window(_window: "BaseWindow", _context: Callable[[], WindowContext]) -> AbstractContextManager[None]:
    """Run the ordinary window loop without reading MCP settings or installing timers."""
    return nullcontext()


@dataclass(frozen=True)
class McpWindow(Generic[Window]):
    """Declare the tool families once, before the entry point has constructed a window."""

    reservations: Mapping[ToolKind, Callable[[Window], Reservation]]
    refresh_files: Callable[[Window], Mapping[FileTarget, Callable[[], None]]] | None = None

    @contextmanager
    def session(self, args: "Namespace") -> Generator[BindWindow[Window], None, None]:
        """Keep the listener alive across window replacements and bind each new window lazily."""
        if not getattr(args, "mcp_server", False):
            yield unbound_window
            return

        factories = dict(self.reservations)
        bridge = TkMcpBridge()
        server = AmcMcpServer(bridge, frozenset(factories), args.mcp_port)
        try:
            server.start()
        except (OSError, ValueError, OverflowError) as exc:
            logging.error(_("Cannot start MCP server: %s"), exc)
            yield unbound_window
            return

        def bind(window: Window, context: Callable[[], WindowContext]) -> AbstractContextManager[None]:
            reservations = {kind: factory(window) for kind, factory in factories.items()}
            for kind, reserve in reservations.items():
                if not callable(reserve):
                    message = f"Missing MCP reservation for {kind.name}"
                    raise TypeError(message)
            refresh = self.refresh_files(window) if self.refresh_files else None
            return bridge.bind(window.root, context(), reservations, refresh_files=refresh)

        try:
            yield bind
        finally:
            server.stop()
