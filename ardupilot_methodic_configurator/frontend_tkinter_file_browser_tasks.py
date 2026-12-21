"""
Run background work off the Tk thread and return results on that thread.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>
SPDX-License-Identifier: GPL-3.0-or-later
"""

from __future__ import annotations

import gc
import logging
import tkinter as tk
from collections.abc import Callable
from concurrent.futures import Future
from threading import Lock, Thread
from typing import NamedTuple, ParamSpec, Protocol, TypeVar

ProgressCallback = Callable[[int, int], None]
ProgressParameters = ParamSpec("ProgressParameters")
_Result = TypeVar("_Result")


def run_tk_worker(root: tk.Misc, work: Callable[[], _Result]) -> _Result:
    """Wait for a worker's result while Tk continues to process events."""
    future: Future[_Result] = Future()
    done = tk.BooleanVar(master=root, value=False)

    def run(worker_future: Future[_Result]) -> None:
        try:
            worker_future.set_result(work())
        except BaseException as exc:  # pylint: disable=broad-exception-caught
            # The worker must settle the future even when a library raises SystemExit.
            worker_future.set_exception(exc)
        finally:
            del worker_future

    # Finalize closed Tk windows on the UI thread before worker allocations trigger garbage collection.
    gc.collect()
    Thread(target=run, args=(future,), name="AMC background operation", daemon=True).start()
    root.after(10, _poll_worker, root, future, done)
    root.wait_variable(done)
    # A worker exception can retain this frame until GC runs on a non-Tk thread.
    del done
    try:
        return future.result()
    finally:
        del future


def _poll_worker(root: tk.Misc, future: Future[_Result], done: tk.BooleanVar) -> None:
    # A self-referencing closure would leave Tk variables for cyclic GC on an arbitrary thread.
    if future.done():
        done.set(True)
    else:
        root.after(40, _poll_worker, root, future, done)


Task = Callable[[Callable[ProgressParameters, None]], object]
TaskCompletion = Callable[[object | None, Exception | None], None]


class _ProgressMessage(NamedTuple):
    args: tuple[object, ...]
    kwargs: dict[str, object]
    deliver: Callable[[], None]


class _DoneMessage(NamedTuple):
    result: object | None
    error: Exception | None


class TaskRunner(Protocol):
    """Scheduling boundary used by the browser and its tests."""

    @property
    def active(self) -> bool: ...

    def start(
        self,
        task: Callable[[Callable[ProgressParameters, None]], object],
        on_progress: Callable[ProgressParameters, None] | None,
        on_done: TaskCompletion,
    ) -> bool: ...


class BackgroundTaskRunner:  # pylint: disable=too-many-instance-attributes
    """Execute one task at a time, sampling its latest progress on the UI thread."""

    POLL_INTERVAL_MS = 50

    def __init__(self, schedule: Callable[[int, Callable[[], None]], object]) -> None:
        self._schedule = schedule
        self._messages_lock = Lock()
        self._pending_progress: _ProgressMessage | None = None
        self._pending_done: _DoneMessage | None = None
        self._last_progress: tuple[tuple[object, ...], dict[str, object]] | None = None
        self._polling = False
        self._thread: Thread | None = None
        self._on_done: TaskCompletion | None = None

    @property
    def active(self) -> bool:
        """Whether a task has been scheduled but not yet delivered."""
        return self._thread is not None

    @property
    def thread(self) -> Thread | None:
        """Expose the worker for orderly shutdown in integration tests."""
        return self._thread

    def start(
        self,
        task: Callable[[Callable[ProgressParameters, None]], object],
        on_progress: Callable[ProgressParameters, None] | None,
        on_done: TaskCompletion,
    ) -> bool:
        """Start work only if no other browser task is pending."""
        if self.active:
            return False
        with self._messages_lock:
            self._pending_progress = None
            self._pending_done = None
        self._last_progress = None
        self._on_done = on_done

        def report_progress(*args: ProgressParameters.args, **kwargs: ProgressParameters.kwargs) -> None:
            def deliver() -> None:
                if on_progress is not None:
                    on_progress(*args, **kwargs)

            # Progress is a snapshot, not an event history. Replacing this
            # slot keeps packet-rate reporting from growing a GUI backlog.
            with self._messages_lock:
                self._pending_progress = _ProgressMessage(args, kwargs, deliver)

        def run() -> None:
            try:
                outcome = _DoneMessage(task(report_progress), None)
            except Exception as error:  # pylint: disable=broad-exception-caught
                outcome = _DoneMessage(None, error)
            # Completion has its own slot, so coalescing can never drop it.
            with self._messages_lock:
                self._pending_done = outcome

        self._thread = Thread(target=run, name="mavftp-browser-task", daemon=True)
        try:
            self._thread.start()
        except Exception:
            self._thread = None
            self._on_done = None
            raise
        self._schedule(self.POLL_INTERVAL_MS, self.poll)
        return True

    def poll(self) -> None:
        """Render at most one snapshot per tick, then yield to the GUI event loop."""
        # Some progress windows pump Tk events while painting on macOS.
        # A nested poll must not deliver completion inside a progress callback.
        if self._polling:
            return
        self._polling = True
        try:
            with self._messages_lock:
                progress = self._pending_progress
                outcome = self._pending_done
                self._pending_progress = None
                self._pending_done = None

            # Never hold the lock while calling Tk or user callbacks. New
            # reports arriving during rendering belong to the next tick.
            if progress is not None and (progress.args, progress.kwargs) != self._last_progress:
                # Retain only values; the delivery closure can own Tk widgets.
                self._last_progress = (progress.args, progress.kwargs)
                try:
                    progress.deliver()
                except Exception:  # pylint: disable=broad-exception-caught
                    logging.exception("File-browser progress callback failed")

            if outcome is None:
                self._schedule(self.POLL_INTERVAL_MS, self.poll)
                return
            completion = self._on_done
            self._thread = None
            self._on_done = None
            # Completion may start another task and enter a modal Tk loop.
            # Its scheduled poll must be allowed to deliver the new result.
            self._polling = False
            if completion is not None:
                completion(outcome.result, outcome.error)
        finally:
            self._polling = False
