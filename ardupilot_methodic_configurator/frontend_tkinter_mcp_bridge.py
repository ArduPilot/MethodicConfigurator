"""
frontend tkinter mcp bridge.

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
from collections.abc import Callable
from concurrent.futures import Future
from contextlib import suppress
from dataclasses import dataclass, field
from queue import Empty, Full, Queue
from shutil import which
from time import monotonic
from tkinter import ttk
from typing import TYPE_CHECKING, Any
from uuid import uuid4

from ardupilot_methodic_configurator import _, __version__
from ardupilot_methodic_configurator.backend_filesystem_program_settings import ProgramSettings
from ardupilot_methodic_configurator.backend_mcp_server import AmcMcpServer, read_token
from ardupilot_methodic_configurator.data_model_mcp_dto import McpErrorCode, McpRequestError, to_jsonable
from ardupilot_methodic_configurator.data_model_mcp_operations import AmcMcpOperations, T
from ardupilot_methodic_configurator.frontend_tkinter_show import show_tooltip

if TYPE_CHECKING:
    from ardupilot_methodic_configurator.frontend_tkinter_parameter_editor import ParameterEditorWindow


@dataclass
class Request:
    """One tool invocation queued for the GUI thread."""

    tool: str
    arguments: dict[str, Any]
    result: Future
    deadline: float
    progress: Callable[[int, int], None] | None = None
    cancelled: threading.Event = field(default_factory=threading.Event)

    def check_deadline(self) -> None:
        """Reject an expired request without accessing Tk or the editor."""
        if self.cancelled.is_set() or monotonic() > self.deadline:
            raise McpRequestError(McpErrorCode.TIMEOUT, "The request expired.")


@dataclass
class DispatchContext:  # pylint: disable=too-many-instance-attributes
    """Request state and guards shared by the GUI dispatch stages."""

    expected_step: str | None
    mutation: bool
    file_operation: bool
    live_read: bool
    session_id: str | None
    check_step: Callable[[], None]
    check: Callable[[], None]
    confirm: Callable[[str, str], None]


class TkMcpBridge:  # pylint: disable=too-many-instance-attributes
    """Dispatch one request per Tk callback, including while dialogs run nested loops."""

    def __init__(self) -> None:
        self._queue: Queue[Request] = Queue(maxsize=32)
        self._lock = threading.Lock()
        self._window: ParameterEditorWindow | None = None
        self._editor_session_id: str | None = None
        self._after: str | None = None
        self._activity: ttk.Button | None = None
        self.server: AmcMcpServer | None = None
        self._stopped = False
        self._log_cache: dict = {}

    def bind(self, window: "ParameterEditorWindow") -> None:
        if self._stopped:
            return
        self._log_cache.clear()
        with self._lock:
            self._window = window
            self._editor_session_id = uuid4().hex
        self._activity = ttk.Button(window.main_frame, text=_("MCP: listening"), command=lambda: self._show_connection(window))
        self._activity.pack(side="bottom")
        if self.server:
            show_tooltip(self._activity, self.server.url)
        self._after = window.root.after(40, self._poll)

    def _show_connection(self, window: "ParameterEditorWindow") -> None:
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
            direct = {"type": "http", "url": server.url, "headers": {"Authorization": "Bearer " + read_token()}}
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
            dialog.clipboard_append(read_token())

        def rotate() -> None:
            server.regenerate_token()
            refresh()

        def stop() -> None:
            self.unbind(window)
            self._stopped = True
            server.stop()
            dialog.destroy()

        refresh()
        for label, action in ((_("Copy token"), copy), (_("Regenerate token"), rotate), (_("Stop MCP server"), stop)):
            ttk.Button(dialog, text=label, command=action).pack(side="left")

    def unbind(self, window: "ParameterEditorWindow") -> None:
        with self._lock:
            if self._window is not window:
                return
            self._window = None
            self._editor_session_id = None
            if self._after is not None:
                with suppress(tk.TclError):
                    window.root.after_cancel(self._after)
            self._after = None
            while not self._queue.empty():
                pending = self._queue.get_nowait().result
                if pending.set_running_or_notify_cancel():
                    pending.set_exception(McpRequestError(McpErrorCode.NO_ACTIVE_EDITOR, "The parameter editor closed."))
        if self._activity is not None:
            with suppress(tk.TclError):
                self._activity.destroy()
        self._activity = None

    async def call(
        self, name: str, arguments: dict[str, Any], progress: Callable[[int, int], None] | None = None
    ) -> dict[str, Any]:
        timeout = (
            600
            if name
            in {
                "amc_navigate",
                "amc_analyze_bin_log",
                "amc_get_fc_parameters",
                "amc_delete_parameters",
                "amc_set_vehicle_component_values",
                "amc_set_parameter_values",
                "amc_add_parameters",
                "amc_set_change_reasons",
                "amc_set_upload_flags",
                "amc_set_manual_override",
            }
            or name.startswith("amc_ftp_")
            else 30
        )
        if name == "amc_navigate":
            setting = ProgramSettings.get_setting("mcp_navigation_timeout_s")
            if isinstance(setting, int) and not isinstance(setting, bool) and setting > 0:
                timeout = setting
        request = Request(name, arguments, Future(), monotonic() + timeout, progress)
        with self._lock:
            if self._window is None:
                if name == "amc_get_status":
                    return {
                        "ok": True,
                        "editor_active": False,
                        "amc_version": __version__,
                        "mcp_api_version": 1,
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
                    }
                raise McpRequestError(McpErrorCode.NO_ACTIVE_EDITOR, "AMC is not in the parameter editor.")
            try:
                self._queue.put_nowait(request)
            except Full as exc:
                raise McpRequestError(McpErrorCode.BUSY, "The editor queue is full.") from exc
        try:
            return await asyncio.wait_for(asyncio.wrap_future(request.result), timeout)
        except asyncio.CancelledError:
            request.cancelled.set()
            raise
        except TimeoutError as exc:
            request.cancelled.set()
            raise McpRequestError(McpErrorCode.TIMEOUT, "The editor did not respond in time.") from exc

    def _poll(self) -> None:
        window = self._window
        if window is None:
            return
        try:
            request = self._queue.get_nowait()
        except Empty:
            pass
        else:
            if request.result.set_running_or_notify_cancel():
                try:
                    result = to_jsonable(self._dispatch(window, request))
                except Exception as exc:  # pylint: disable=broad-exception-caught
                    # Propagate any GUI exception to the requesting handler.
                    request.result.set_exception(exc)
                else:
                    request.result.set_result(result)
        if self._window is window:
            self._after = window.root.after(40, self._poll)

    def _dispatch(self, window: "ParameterEditorWindow", request: Request) -> dict[str, Any]:
        expected = request.arguments.get("expected_step")
        mutation = expected is not None and request.tool != "amc_validate_current_step"
        file_operation = request.tool.startswith("amc_ftp_")
        live_read = request.tool == "amc_get_fc_parameters" and request.arguments.get("source") == "live"
        active_session_id = self._editor_session_id

        def check_step() -> None:
            request.check_deadline()
            if self._window is not window:
                raise McpRequestError(McpErrorCode.TIMEOUT, "The request expired.")
            if mutation and (
                self._editor_session_id is None or request.arguments.get("editor_session_id") != self._editor_session_id
            ):
                raise McpRequestError(McpErrorCode.EDITOR_CHANGED, "Inspect the active editor again before making changes.")
            current_step = window.parameter_editor.current_file
            if expected is not None and expected != current_step:
                raise McpRequestError(McpErrorCode.STEP_CHANGED, "The user changed steps.", current_step=current_step)

        def check() -> None:
            check_step()
            if window.navigation_lock.locked or window.editor_workflow_active:
                raise McpRequestError(McpErrorCode.BUSY, "The editor is performing another operation.")
            if (mutation or file_operation or live_read) and window.controller_reader_busy:
                raise McpRequestError(McpErrorCode.BUSY, "The editor is performing another operation.")

        def confirm(key: str, message: str) -> None:
            check()
            accepted = ProgramSettings.get_setting("mcp_confirmations/" + key) is False or window.ui.ask_yesno(
                _("AI assistant request"), message
            )
            check()
            if not accepted:
                raise McpRequestError(McpErrorCode.USER_DECLINED, "The user declined in AMC.")

        context = DispatchContext(
            expected,
            mutation,
            file_operation,
            live_read,
            active_session_id,
            check_step,
            check,
            confirm,
        )
        result = self._execute_request(window, request, context)
        if self._window is window and self._editor_session_id == context.session_id:
            if request.tool == "amc_set_vehicle_component_values":
                window.reload_inline_component_editor()
            if (context.mutation or context.live_read) and (
                result.get("ok") or window.parameter_editor.current_file == context.expected_step
            ):
                if not context.file_operation:
                    self._refresh_table(window, context.session_id, commit_edit=context.live_read)
                logging.info("MCP %s completed for step %r with ok=%s", request.tool, context.expected_step, result.get("ok"))
        return {**result, "editor_session_id": context.session_id}

    def _execute_request(self, window: "ParameterEditorWindow", request: Request, context: DispatchContext) -> dict[str, Any]:
        services = self._services(window, request, context.confirm, context.check)
        services.upload_names = lambda: window.parameter_editor_table.get_upload_selected_params(window.gui_complexity)
        services.navigate = lambda filename: window.navigate_to_step(
            filename, before_switch=context.check_step, allow_auto_skip=False
        )
        services.apply_components = lambda components: window.apply_component_changes(components, before_apply=context.check)
        if context.file_operation and window.file_browser_open:
            raise McpRequestError(McpErrorCode.BUSY, "Close the file browser first.")
        if request.tool == "amc_analyze_bin_log" and window.log_analysis_running:
            raise McpRequestError(McpErrorCode.BUSY, "Another log analysis is running.")
        if request.tool == "amc_get_status":
            return {
                **services.amc_get_status(),
                "editor_session_id": context.session_id,
                "navigation_locked": window.navigation_lock.locked,
                "file_browser_open": window.file_browser_open,
            }
        context.check()
        if context.mutation:
            self._prepare_mutation(window, request, context.check)
        self._confirm_optional(request, context.confirm)
        execute: Callable[..., dict[str, Any]] = getattr(services, request.tool)
        arguments = {key: value for key, value in request.arguments.items() if key != "editor_session_id"}
        try:
            result = execute(**arguments)
        except McpRequestError as exc:
            logging.info("MCP %s failed for step %r: %s", request.tool, context.expected_step, exc.result["code"])
            raise
        return result

    def _refresh_table(self, window: "ParameterEditorWindow", session_id: str | None, *, commit_edit: bool) -> None:
        if commit_edit:
            # The user may have started typing while Tk was waiting on the controller.
            window.commit_focused_parameter_edit()
            if self._window is not window or self._editor_session_id != session_id:
                return
        position = window.parameter_editor_table.canvas.yview()
        window.repopulate_parameter_table_without_skipping()
        window.parameter_editor_table.canvas.yview_moveto(position[0])

    def _prepare_mutation(self, window: "ParameterEditorWindow", request: Request, check: Callable[[], None]) -> None:
        window.commit_focused_parameter_edit()
        window.root.focus_set()
        window.root.update_idletasks()
        check()
        counts = {key: len(value) for key, value in request.arguments.items() if isinstance(value, (dict, list))}
        logging.info(
            "MCP %s requested for step %r, item counts %s", request.tool, request.arguments.get("expected_step"), counts
        )
        if self._activity is not None:
            self._activity.configure(text=_("MCP: {tool}").format(tool=request.tool))

    def _services(
        self,
        window: "ParameterEditorWindow",
        request: Request,
        confirm: Callable[[str, str], None],
        check_request: Callable[[], None],
    ) -> AmcMcpOperations:
        services = AmcMcpOperations(window.parameter_editor, confirm, window.gui_complexity, check_request=check_request)
        services.allowed_dirs = ProgramSettings.mcp_allowed_log_dirs()
        services.run_worker = lambda work, *, uses_controller: self._run_worker(window, work, uses_controller=uses_controller)
        services.progress = request.progress
        services.check_worker_request = request.check_deadline
        limit = ProgramSettings.get_setting("mcp_max_log_size_bytes")
        if isinstance(limit, int) and not isinstance(limit, bool) and limit > 0:
            services.max_log_size_bytes = limit
        services.extract_log = window.ui.extract_log_data
        services.analyze_log = window.ui.analyze_log_data
        services.load_doc = window.ui.load_apm_doc
        services.show_report = window.show_log_availability_report
        services.log_cache = self._log_cache
        return services

    @staticmethod
    def _confirm_optional(request: Request, confirm: Callable[[str, str], None]) -> None:
        policy = {
            "amc_set_parameter_values": "value_edit",
            "amc_set_change_reasons": "reason_edit",
            "amc_set_upload_flags": "flag_edit",
            "amc_set_manual_override": "flag_edit",
            "amc_add_parameters": "add_parameter",
            "amc_analyze_bin_log": "log_analysis",
        }.get(request.tool)
        if request.tool == "amc_get_fc_parameters" and request.arguments.get("source") == "live":
            policy = "live_read"
        if policy and ProgramSettings.get_setting("mcp_confirmations/" + policy) is True:
            confirm(policy, _("Allow {tool} in the current step?").format(tool=request.tool))

    @staticmethod
    def _run_worker(  # pylint: disable=broad-exception-caught
        window: "ParameterEditorWindow", work: Callable[[], T], *, uses_controller: bool
    ) -> T:
        """Keep Tk processing events while the worker exclusively owns the link."""
        future: Future[T] = Future()
        done = tk.BooleanVar(master=window.root, value=False)

        def run() -> None:
            try:
                future.set_result(work())
            except BaseException as exc:
                # Settle the future even when a library exits the worker thread.
                future.set_exception(exc)

        def poll() -> None:
            if future.done():
                done.set(True)
            else:
                window.root.after(40, poll)

        with window.mcp_operation(uses_controller=uses_controller):
            threading.Thread(target=run, name="AMC MCP operation", daemon=True).start()
            window.root.after(10, poll)
            window.root.wait_variable(done)
            return future.result()
