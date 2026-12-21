"""
Dispatch editor, file transfer and log analysis MCP requests through Tk.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

import asyncio
import json
import logging
import sys
import threading
import tkinter as tk
from collections.abc import Callable, Generator, Mapping
from concurrent.futures import Future
from contextlib import AbstractContextManager, ExitStack, contextmanager, nullcontext, suppress
from dataclasses import dataclass, field
from functools import partial
from queue import Empty, Full, Queue
from shutil import which
from time import monotonic
from tkinter import ttk
from typing import TYPE_CHECKING, Any, Generic, TypeVar
from uuid import uuid4

from ardupilot_methodic_configurator import _, __version__
from ardupilot_methodic_configurator.backend_filesystem_program_settings import ProgramSettings
from ardupilot_methodic_configurator.backend_mcp_server import AmcMcpServer
from ardupilot_methodic_configurator.backend_mcp_session import read_token
from ardupilot_methodic_configurator.data_model_local_path_policy import LocalPathPolicy
from ardupilot_methodic_configurator.data_model_mcp_dto import McpErrorCode, McpRequestError, WireResult
from ardupilot_methodic_configurator.data_model_mcp_operations import (
    MAX_LOG_SIZE_BYTES,
    AmcMcpOperations,
    EditorOperations,
    LogAnalysisPipeline,
    OperationContext,
    T,
    WindowContext,
)
from ardupilot_methodic_configurator.data_model_mcp_tool_policy import FileTarget, Tool, ToolKind
from ardupilot_methodic_configurator.data_model_parameter_editor import LogAnalysisInputs
from ardupilot_methodic_configurator.frontend_tkinter_base_window import ask_yesno_popup
from ardupilot_methodic_configurator.frontend_tkinter_show import show_tooltip
from ardupilot_methodic_configurator.plugins.frontend_tkinter_control_surface_setup import ControlSurfaceSetupView

if TYPE_CHECKING:
    from argparse import Namespace

    from ardupilot_methodic_configurator.backend_filesystem import LocalFilesystem
    from ardupilot_methodic_configurator.data_model_parameter_editor import ParameterEditor
    from ardupilot_methodic_configurator.frontend_tkinter_base_window import BaseWindow
    from ardupilot_methodic_configurator.frontend_tkinter_parameter_editor import ParameterEditorWindow
    from ardupilot_methodic_configurator.log_analysis.data_model_log_analysis import LogSummary


Reservation = Callable[[], AbstractContextManager[bool]]
Window = TypeVar("Window", bound="BaseWindow")
BindWindow = Callable[[Window, Callable[[], WindowContext]], AbstractContextManager[None]]


def _positive_setting(key: str, default: int) -> int:
    value = ProgramSettings.get_setting(key)
    return value if isinstance(value, int) and not isinstance(value, bool) and value > 0 else default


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
        analysis=LogAnalysisPipeline(_positive_setting("mcp_max_log_size_bytes", MAX_LOG_SIZE_BYTES)),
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
        analysis=LogAnalysisPipeline(_positive_setting("mcp_max_log_size_bytes", MAX_LOG_SIZE_BYTES)),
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


@dataclass
class EditorSession:
    """Keep edits scoped to one parameter editor, even when two projects have the same steps."""

    window: "ParameterEditorWindow"
    session_id: str = field(default_factory=lambda: uuid4().hex)
    activity: ttk.Button | None = None

    def dispatch(self, request: Request) -> WireResult:
        window = self.window
        tool = request.tool
        expected = request.arguments.get("expected_step")
        live_read = tool.method is EditorOperations.amc_get_fc_parameters and request.arguments.get("source") == "live"
        editing = tool.policy.requires_editor_session

        def check_step() -> None:
            request.check_deadline()
            if editing and request.arguments.get("editor_session_id") != self.session_id:
                raise McpRequestError(McpErrorCode.EDITOR_CHANGED, "Inspect the active editor again before making changes.")
            current_step = window.parameter_editor.current_file
            if expected is not None and expected != current_step:
                raise McpRequestError(McpErrorCode.STEP_CHANGED, "The user changed steps.", current_step=current_step)

        def check() -> None:
            check_step()
            if (
                window.navigation_lock.locked
                or window.editor_workflow_active
                or ((editing or live_read) and window.controller_reader_busy)
            ):
                raise McpRequestError(McpErrorCode.BUSY, "The editor is performing another operation.")
            plugin_view = window.current_plugin_view
            if (
                (editing or live_read)
                and isinstance(plugin_view, ControlSurfaceSetupView)
                and plugin_view.has_uncommitted_text()
            ):
                raise McpRequestError(McpErrorCode.BUSY, "Finish editing the control surface setup field before retrying.")

        def confirm(key: str, message: str) -> None:
            check()
            accepted = ProgramSettings.get_setting("mcp_confirmations/" + key) is False or window.ui.ask_yesno(
                _("AI assistant request"), message
            )
            check()
            if not accepted:
                raise McpRequestError(McpErrorCode.USER_DECLINED, "The user declined in AMC.")

        services = EditorOperations(window.parameter_editor, confirm, window.gui_complexity, check_request=check)
        services.presence_check_pending = window.parameter_presence_check_is_pending_for_current_file
        services.upload_names = lambda: window.parameter_editor_table.get_upload_selected_params(window.gui_complexity)
        services.navigate = lambda filename: window.navigate_to_step(filename, before_switch=check_step, allow_auto_skip=False)
        services.apply_components = lambda components: window.apply_component_changes(components, before_apply=check)
        if tool.method is EditorOperations.amc_get_status:
            return tool.invoke(
                services,
                request.arguments,
                editor_session_id=self.session_id,
                navigation_locked=window.navigation_lock.locked,
                file_browser_open=window.file_browser_open,
            )

        check()
        if editing:
            window.commit_focused_parameter_edit()
            window.root.focus_set()
            window.root.update_idletasks()
            check()
            logging.info("MCP %s requested for step %r", tool.name, expected)
        confirmation = "live_read" if live_read else tool.policy.optional_confirmation
        if confirmation and ProgramSettings.get_setting("mcp_confirmations/" + confirmation) is True:
            confirm(confirmation, _("Allow {tool} in the current step?").format(tool=tool.name))

        arguments = {key: value for key, value in request.arguments.items() if key != "editor_session_id"}
        if live_read:
            return self._live_read(services, request)
        result = tool.invoke(services, arguments, editor_session_id=self.session_id)
        if tool.method is EditorOperations.amc_set_vehicle_component_values:
            window.reload_inline_component_editor()
        if editing and (not result.is_error or window.parameter_editor.current_file == expected):
            self._refresh_table()
        return result

    def _live_read(self, services: EditorOperations, request: Request) -> WireResult:
        window = self.window
        reconciling = False

        def commit_live_edit() -> None:
            nonlocal reconciling
            window.commit_focused_parameter_edit()
            reconciling = True

        services.before_live_reconcile = commit_live_edit
        services.check_worker_request = request.check_deadline
        services.progress = request.progress
        services.run_worker = partial(TkMcpBridge.run_worker, window.root)
        with window.reserve_operation(uses_controller=True) as available:
            if not available:
                raise McpRequestError(McpErrorCode.BUSY, "The controller is busy.")
            try:
                return request.tool.invoke(services, request.arguments, editor_session_id=self.session_id)
            finally:
                # A cancelled batch can still have updated the controller cache.
                if reconciling:
                    self._refresh_table()

    def _refresh_table(self) -> None:
        canvas = self.window.parameter_editor_table.canvas
        position = canvas.yview()
        self.window.repopulate_parameter_table_without_skipping()
        canvas.yview_moveto(position[0])


class TkMcpBridge:
    """Serve one active window and run its MCP requests one at a time."""

    def __init__(self) -> None:
        self._queue: Queue[Request] = Queue(maxsize=32)
        self._lock = threading.Lock()
        self._bound = False
        self._after = ""
        self.server: AmcMcpServer | None = None
        self.stopped = False
        self._active: Request | None = None

    def _show_connection(self, session: EditorSession) -> None:
        window = session.window
        server = self.server
        if server is None:
            return
        dialog = tk.Toplevel(window.root)
        dialog.title(_("MCP server"))
        dialog.transient(window.root)
        text = tk.Text(dialog, width=82, height=22, wrap="word")
        text.pack(fill="both", expand=True)

        def refresh() -> None:
            frozen = getattr(sys, "frozen", False)
            command = sys.executable if frozen else which("amc_mcp_proxy") or "amc_mcp_proxy"
            args = ["--mcp-stdio-proxy"] if frozen else []
            args.extend(["--mcp-port", str(server.port)])
            direct = {"type": "http", "url": server.url, "headers": {"Authorization": "Bearer " + read_token(server.port)}}
            proxy = {"command": command, "args": args}
            text.configure(state="normal")
            text.delete("1.0", "end")
            text.insert(
                "end",
                "VS Code (.vscode/mcp.json)\n"
                + json.dumps({"servers": {"amc": direct}}, indent=2)
                + "\n\nClaude Desktop\n"
                + json.dumps({"mcpServers": {"amc": proxy}}, indent=2),
            )
            text.configure(state="disabled")

        def copy() -> None:
            dialog.clipboard_clear()
            dialog.clipboard_append(read_token(server.port))

        def rotate() -> None:
            server.regenerate_token()
            refresh()

        def stop() -> None:
            self.stopped = True
            if self._active is not None:
                self._active.cancelled.set()
            self._reject_pending()
            if session.activity is not None:
                session.activity.destroy()
                session.activity = None
            server.stop()
            dialog.destroy()

        refresh()
        for label, action in ((_("Copy token"), copy), (_("Regenerate token"), rotate), (_("Stop MCP server"), stop)):
            ttk.Button(dialog, text=label, command=action).pack(side="left")

    @contextmanager
    def bind(
        self,
        root: tk.Tk | tk.Toplevel,
        window: WindowContext,
        reservations: Mapping[ToolKind, Reservation],
        *,
        editor: EditorSession | None = None,
        refresh_files: Mapping[FileTarget, Callable[[], None]] | None = None,
    ) -> Generator[None, None, None]:
        """Associate requests with this window for the lifetime of its event loop."""

        def dispatch(request: Request) -> WireResult:
            request.check_deadline()
            policy = request.tool.policy
            if editor is not None and editor.activity is not None:
                editor.activity.configure(text=_("MCP: {tool}").format(tool=request.tool.name))
            if policy.kind is ToolKind.EDITOR:
                if editor is None:
                    raise McpRequestError(McpErrorCode.NO_ACTIVE_EDITOR, "No parameter editor is available.")
                return editor.dispatch(request)
            with ExitStack() as after_release, reservations[policy.kind]() as available:
                if not available:
                    raise McpRequestError(McpErrorCode.BUSY, "The window is performing another operation.")

                def run_worker(work: Callable[[], T]) -> T:
                    # A transfer may change files before failing. Relist after unlocking, even on errors.
                    if refresh_files is not None and policy.writes is not None:
                        after_release.callback(self._refresh_file_panel, refresh_files, policy.writes)
                    return self.run_worker(root, work)

                context = OperationContext(
                    window=window,
                    ask_user=partial(ask_yesno_popup, _("MCP file operation")),
                    run_worker=run_worker,
                    check_request=request.check_deadline,
                    notify_progress=request.progress,
                )
                if (
                    request.tool.method is AmcMcpOperations.amc_analyze_bin_log
                    and ProgramSettings.get_setting("mcp_confirmations/log_analysis") is True
                ):
                    context.confirm(_("Allow {tool} in the current step?").format(tool=request.tool.name))
                return request.tool.invoke(AmcMcpOperations(context), request.arguments)

        if editor is not None and self.server is not None:
            editor.activity = ttk.Button(
                editor.window.main_frame, text=_("MCP: listening"), command=partial(self._show_connection, editor)
            )
            editor.activity.pack(side="bottom")
            show_tooltip(editor.activity, self.server.url)
        try:
            self._after = root.after(40, partial(self._poll, root, dispatch))
            with self._lock:
                self._bound = True
            yield
        finally:
            self._reject_pending()
            with suppress(tk.TclError):
                root.after_cancel(self._after)
            if editor is not None and editor.activity is not None:
                with suppress(tk.TclError):
                    editor.activity.destroy()

    def _reject_pending(self) -> None:
        with self._lock:
            self._bound = False
            while not self._queue.empty():
                pending = self._queue.get_nowait().result
                if pending.set_running_or_notify_cancel():
                    pending.set_exception(McpRequestError(McpErrorCode.NO_ACTIVE_EDITOR, "The AMC window closed."))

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
                self._active = request
                try:
                    result = dispatch(request)
                except Exception as exc:  # pylint: disable=broad-exception-caught
                    result = WireResult.from_exception(request.tool.name, exc)
                finally:
                    self._active = None
                # Only detached data may cross threads. Tracebacks retain Tk objects.
                request.result.set_result(result)
        if self._bound:
            self._after = root.after(40, partial(self._poll, root, dispatch))

    async def call(self, tool: Tool, arguments: dict[str, Any], progress: Callable[[int, int], None]) -> WireResult:
        """Wait for a Tk request and propagate client cancellation to its worker."""
        timeout = tool.policy.timeout_seconds
        if tool.method is EditorOperations.amc_navigate:
            timeout = _positive_setting("mcp_navigation_timeout_s", timeout)
        request = Request(tool, arguments, monotonic() + timeout, progress)
        with self._lock:
            if not self._bound:
                if tool.method is EditorOperations.amc_get_status:
                    return WireResult.success(
                        editor_active=False,
                        amc_version=__version__,
                        mcp_api_version=1,
                        **dict.fromkeys(
                            (
                                "vehicle_type",
                                "project_firmware_version",
                                "vehicle_dir",
                                "editor_session_id",
                                "fc",
                                "current_step",
                                "step_number",
                                "step_count",
                                "phase",
                                "gui_complexity",
                                "upload_column_visible",
                                "navigation_locked",
                                "has_unsaved_changes",
                                "file_browser_open",
                            )
                        ),
                    )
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
    def run_worker(root: tk.Tk | tk.Toplevel, work: Callable[[], T]) -> T:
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
    editor_session: Callable[[Window], EditorSession] | None = None

    def bind(self, bridge: TkMcpBridge, window: Window, context: Callable[[], WindowContext]) -> AbstractContextManager[None]:
        """Bind the window's tool callbacks to a running bridge."""
        if bridge.stopped:
            return unbound_window(window, context)
        reservations = {kind: factory(window) for kind, factory in self.reservations.items()}
        for kind, reserve in reservations.items():
            if not callable(reserve):
                message = f"Missing MCP reservation for {kind.name}"
                raise TypeError(message)
        refresh = self.refresh_files(window) if self.refresh_files else None
        editor = self.editor_session(window) if self.editor_session else None
        return bridge.bind(window.root, context(), reservations, editor=editor, refresh_files=refresh)

    @contextmanager
    def session(self, args: "Namespace") -> Generator[BindWindow[Window], None, None]:
        """Keep the listener alive across window replacements and bind each new window lazily."""
        enabled = self.editor_session is not None and ProgramSettings.get_setting("mcp_server_enabled") is True
        if not enabled and not getattr(args, "mcp_server", False):
            yield unbound_window
            return

        kinds = set(self.reservations)
        if self.editor_session is not None:
            kinds.add(ToolKind.EDITOR)
        bridge = TkMcpBridge()
        server = AmcMcpServer(bridge, frozenset(kinds), args.mcp_port)
        try:
            server.start()
        except (OSError, ValueError, OverflowError) as exc:
            logging.error(_("Cannot start MCP server: %s"), exc)
            yield unbound_window
            return

        bridge.server = server
        try:
            yield partial(self.bind, bridge)
        finally:
            server.stop()
            bridge.server = None
