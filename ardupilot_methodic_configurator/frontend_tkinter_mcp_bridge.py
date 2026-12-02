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
from collections.abc import Callable, Generator
from concurrent.futures import Future
from contextlib import AbstractContextManager, contextmanager, nullcontext, suppress
from dataclasses import dataclass, field
from functools import partial
from pathlib import Path
from queue import Empty, Full, Queue
from time import monotonic
from typing import TYPE_CHECKING, Any

from ardupilot_methodic_configurator import _
from ardupilot_methodic_configurator.backend_filesystem_program_settings import ProgramSettings
from ardupilot_methodic_configurator.backend_mcp_server import AmcMcpServer
from ardupilot_methodic_configurator.data_model_mcp_dto import McpErrorCode, McpRequestError, to_jsonable
from ardupilot_methodic_configurator.data_model_mcp_operations import AmcMcpOperations, Result, T
from ardupilot_methodic_configurator.data_model_mcp_tool_policy import TOOL_POLICIES, ToolKind
from ardupilot_methodic_configurator.frontend_tkinter_base_window import ask_yesno_popup

if TYPE_CHECKING:
    from argparse import Namespace

    from ardupilot_methodic_configurator.data_model_parameter_editor import ParameterEditor
    from ardupilot_methodic_configurator.log_analysis.data_model_log_analysis import LogSummary


@dataclass
class Request:
    """A tool call waiting for or running on the Tk thread."""

    name: str
    arguments: dict[str, Any]
    deadline: float
    progress: Callable[[int, int], None]
    result: Future[Result] = field(default_factory=Future)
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
        self.active = False

    @contextmanager
    def bind(
        self,
        root: tk.Tk | tk.Toplevel,
        editor: "ParameterEditor",
        *,
        show_report: Callable[["LogSummary"], object] = lambda _summary: None,
        operation: Callable[[ToolKind], AbstractContextManager[None]] = lambda _kind: nullcontext(),
        selected_log: str | None = None,
    ) -> Generator[None, None, None]:
        """Associate requests with this window for the lifetime of its event loop."""
        allowed_dirs = ProgramSettings.mcp_allowed_log_dirs()
        if selected_log is not None:
            allowed_dirs.append(str(Path(selected_log).resolve()))
        log_cache: Result = {}
        after: str

        def poll() -> None:
            nonlocal after
            try:
                request = self._queue.get_nowait()
            except Empty:
                pass
            else:
                if request.result.set_running_or_notify_cancel():
                    try:
                        self.active = True
                        request.check_deadline()
                        with operation(TOOL_POLICIES[request.name].kind):
                            services = AmcMcpOperations(
                                editor,
                                confirm=partial(self._confirm, request),
                                run_worker=partial(self._run_worker, root),
                                check_request=request.check_deadline,
                                progress=request.progress,
                                allowed_dirs=allowed_dirs,
                                log_cache=log_cache,
                                show_report=show_report,
                            )
                            result = getattr(services, request.name)(**request.arguments)
                        request.result.set_result(to_jsonable(result))
                    except Exception as exc:  # pylint: disable=broad-exception-caught
                        # Forward callback failures to the HTTP handler.
                        request.result.set_exception(exc)
                    finally:
                        self.active = False
            after = root.after(40, poll)

        after = root.after(40, poll)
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
                root.after_cancel(after)

    async def call(self, name: str, arguments: dict[str, Any], progress: Callable[[int, int], None]) -> Result:
        """Wait for a Tk request and propagate client cancellation to its worker."""
        timeout = TOOL_POLICIES[name].timeout_seconds
        request = Request(name, arguments, monotonic() + timeout, progress)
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
    def _confirm(request: Request, message: str) -> None:
        request.check_deadline()
        accepted = ask_yesno_popup(_("MCP file operation"), message)
        request.check_deadline()
        if not accepted:
            raise McpRequestError(McpErrorCode.USER_DECLINED, "The user declined in AMC.")

    @staticmethod
    def _run_worker(root: tk.Tk | tk.Toplevel, work: Callable[[], T]) -> T:
        """Wait for worker completion while Tk continues to process events."""
        future: Future[T] = Future()
        done = tk.BooleanVar(master=root, value=False)

        def run() -> None:
            try:
                future.set_result(work())
            except BaseException as exc:  # pylint: disable=broad-exception-caught
                # The worker must settle the future even when a library raises SystemExit.
                future.set_exception(exc)

        def poll() -> None:
            if future.done():
                done.set(True)
            else:
                root.after(40, poll)

        threading.Thread(target=run, name="AMC MCP operation", daemon=True).start()
        root.after(10, poll)
        root.wait_variable(done)
        return future.result()


@contextmanager
def mcp_session(args: "Namespace", *kinds: ToolKind) -> Generator[TkMcpBridge | None, None, None]:
    """Start the optional HTTP server and stop it when this entry point finishes."""
    if not getattr(args, "mcp_server", False):
        yield None
        return

    bridge = TkMcpBridge()
    server = AmcMcpServer(bridge, frozenset(kinds), args.mcp_port)
    try:
        server.start()
    except (OSError, ValueError, OverflowError) as exc:
        logging.error(_("Cannot start MCP server: %s"), exc)
        yield None
        return

    try:
        yield bridge
    finally:
        server.stop()
