#!/usr/bin/env python3

"""
Tests for the frontend_tkinter_progress_window.py file.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2024-2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

import contextlib
import gc
import tkinter as tk
from collections.abc import Generator
from threading import Event, get_ident
from unittest.mock import MagicMock, patch
from weakref import finalize

import pytest

from ardupilot_methodic_configurator.data_model_transfer_progress import TransferProgress
from ardupilot_methodic_configurator.frontend_tkinter_progress_window import (
    ProgressWindow,
    TkThreadCallbacks,
    update_flight_controller_restart_progress,
)
from ardupilot_methodic_configurator.tempcal_imu import PROGRESS_DONE


@pytest.fixture
def progress_window(tk_root) -> Generator[ProgressWindow, None, None]:
    """Fixture providing a ProgressWindow ready for user interaction testing."""
    # Block all macOS Tkinter rendering traps and infinite waits
    with (
        patch("ardupilot_methodic_configurator.frontend_tkinter_base_window.BaseWindow.center_window"),
        patch("ardupilot_methodic_configurator.frontend_tkinter_base_window.BaseWindow.center_window_on_screen"),
        patch("tkinter.Misc.wait_visibility"),
        patch("tkinter.Misc.wait_window"),
        patch("tkinter.Misc.update"),
        patch("tkinter.Misc.update_idletasks"),
    ):
        window = ProgressWindow(tk_root, title="Test Progress", message="Progress: {}/{}", width=300, height=80)
        yield window
        # Cleanup
        with contextlib.suppress(Exception):
            window.destroy()


@pytest.fixture
def lazy_progress_window(tk_root) -> Generator[ProgressWindow, None, None]:
    """Fixture providing a ProgressWindow that only shows when progress is updated."""
    # Block all macOS Tkinter rendering traps and infinite waits
    with (
        patch("ardupilot_methodic_configurator.frontend_tkinter_base_window.BaseWindow.center_window"),
        patch("ardupilot_methodic_configurator.frontend_tkinter_base_window.BaseWindow.center_window_on_screen"),
        patch("tkinter.Misc.wait_visibility"),
        patch("tkinter.Misc.wait_window"),
        patch("tkinter.Misc.update"),
        patch("tkinter.Misc.update_idletasks"),
    ):
        window = ProgressWindow(
            tk_root, title="Lazy Progress", message="Processing: {}/{}", only_show_when_update_progress_called=True
        )
        yield window
        # Cleanup
        with contextlib.suppress(Exception):
            window.destroy()


class TestProgressWindowUserExperience:  # pylint: disable=redefined-outer-name,too-many-public-methods
    """Test ProgressWindow from the user's perspective - focusing on progress indication behavior."""

    @pytest.mark.parametrize("parent_visible", [True, False])
    @pytest.mark.parametrize("lazy", [True, False])
    def test_user_sees_progress_owned_by_visible_parent_or_independent_of_hidden_parent(
        self, tk_root: tk.Tk, parent_visible: bool, lazy: bool
    ) -> None:
        """
        Progress stays associated with a visible parent and can appear without one.

        GIVEN: A visible application window or withdrawn initialization parent
        WHEN: Its eager or lazy progress window appears
        THEN: Only the visible parent owns it, and progress is visible in both cases
        """
        parent = tk.Toplevel(tk_root)
        if not parent_visible:
            parent.withdraw()
        parent.update_idletasks()
        window = ProgressWindow(parent, title="Progress", only_show_when_update_progress_called=lazy)
        try:
            window.update_progress_bar(10, 100)
            window.progress_window.update_idletasks()

            assert str(window.progress_window.transient()) == (str(parent) if parent_visible else "")
            assert window.progress_window.winfo_viewable()
        finally:
            window.destroy()
            parent.destroy()

    def test_user_sees_progress_window_with_initial_state(self, progress_window) -> None:
        """
        User sees a progress window that displays initial progress state.

        GIVEN: A progress window is created for a long-running task
        WHEN: The window is first shown
        THEN: The user sees the correct title and initial progress (0/0)
        """
        # Verify window title
        assert progress_window.progress_window.title() == "Test Progress"

        # Verify initial progress state
        assert progress_window.progress_label.cget("text") == "Progress: 0/0"
        assert progress_window.progress_bar["value"] == 0
        assert progress_window.progress_bar["maximum"] == 100

    def test_invalid_master_is_reported_before_centering(self) -> None:
        """Progress windows warn when their parent is not a Tk window."""
        fake_window = MagicMock()
        fake_window.tk.call.side_effect = ["x11", "1.0"]
        fake_window.winfo_fpixels.return_value = 96
        fake_frame = MagicMock()
        fake_progress_bar = MagicMock()
        fake_label = MagicMock()

        class FakeToplevel:  # pylint: disable=too-few-public-methods
            """Return a widget double while remaining valid for isinstance checks."""

            def __new__(cls, *_args: object, **_kwargs: object) -> MagicMock:
                return fake_window

        with (
            patch("ardupilot_methodic_configurator.frontend_tkinter_progress_window.tk.Toplevel", FakeToplevel),
            patch("ardupilot_methodic_configurator.frontend_tkinter_progress_window.ttk.Frame", return_value=fake_frame),
            patch(
                "ardupilot_methodic_configurator.frontend_tkinter_progress_window.ttk.Progressbar",
                return_value=fake_progress_bar,
            ),
            patch("ardupilot_methodic_configurator.frontend_tkinter_progress_window.ttk.Label", return_value=fake_label),
            patch("ardupilot_methodic_configurator.frontend_tkinter_progress_window.BaseWindow.center_window"),
            patch("ardupilot_methodic_configurator.frontend_tkinter_progress_window.logging_error") as log_error,
        ):
            ProgressWindow(object(), title="Test", only_show_when_update_progress_called=True)

        log_error.assert_called_once_with(
            "ProgressWindow: master is not a tk.Tk or tk.Toplevel instance, window centering may fail"
        )

    def test_user_sees_progress_updates_during_task_execution(self, progress_window) -> None:
        """
        User sees progress updates as a task executes.

        GIVEN: A progress window is showing task progress
        WHEN: The task reports progress updates
        THEN: The user sees accurate progress indication and messages
        """
        # Update to 50% progress
        progress_window.update_progress_bar(50, 100)

        assert progress_window.progress_bar["value"] == 50
        assert progress_window.progress_bar["maximum"] == 100
        assert progress_window.progress_label.cget("text") == "Progress: 50/100"

        # Update to 75% progress
        progress_window.update_progress_bar(75, 100)

        assert progress_window.progress_bar["value"] == 75
        assert progress_window.progress_label.cget("text") == "Progress: 75/100"

    def test_user_sees_progress_message_change_during_task_execution(self, progress_window) -> None:
        """A caller can replace the progress message for a new task stage."""
        progress_window.update_progress_bar_with_message(30, 100, "Reconnect attempt 1 of 3")

        assert progress_window.progress_bar["value"] == 30
        assert progress_window.progress_bar["maximum"] == 100
        assert progress_window.progress_label.cget("text") == "Reconnect attempt 1 of 3"

    def test_user_keeps_window_stacking_order_while_progress_updates(self, progress_window: ProgressWindow) -> None:
        """
        Progress updates repaint the window without repeatedly raising it.

        GIVEN: A progress window has already been shown above its parent
        WHEN: A transfer reports further progress
        THEN: The bar advances without changing the user's window stacking order
        """
        with patch.object(progress_window.progress_window, "lift") as lift:
            progress_window.update_progress_bar(30, 100)
            progress_window.update_progress_bar(60, 100)

        lift.assert_not_called()
        assert progress_window.progress_bar["value"] == 60
        assert progress_window.progress_label.cget("text") == "Progress: 60/100"

    def test_restart_progress_does_not_assume_three_reconnect_attempts(self) -> None:
        """The restart UI leaves the retry count unspecified when it is not supplied."""
        progress_window = MagicMock()

        update_flight_controller_restart_progress(progress_window, 43, 100)

        progress_window.update_progress_bar_with_message.assert_called_once_with(
            43,
            100,
            "Reconnecting to flight controller",
        )

    def test_user_sees_progress_window_close_when_task_completes(self, progress_window) -> None:
        """
        User sees progress window automatically close when task completes.

        GIVEN: A progress window is tracking task completion
        WHEN: The task reaches 100% completion
        THEN: The progress window closes automatically
        """
        # Complete the task
        progress_window.update_progress_bar(100, 100)

        # Window should be destroyed
        assert not progress_window.progress_window.winfo_exists()

    def test_user_can_reuse_restart_progress_window_after_reconnect(self, tk_root) -> None:
        """Restart progress remains available if a later validation retry resets the FC again."""
        window = ProgressWindow(
            tk_root,
            title="Restarting Flight Controller",
            message="Reset command sent",
            auto_close_on_complete=False,
        )

        update_flight_controller_restart_progress(window, 100, 100)
        assert window.progress_window.winfo_exists()

        update_flight_controller_restart_progress(window, 10, 100)
        assert window.progress_label.cget("text") == "Reset command sent"
        window.destroy()

    def test_user_sees_special_progress_for_long_running_tasks(self, progress_window) -> None:
        """
        User sees special progress indication for tasks that take longer than expected.

        GIVEN: A task is taking much longer than expected (300% of estimated time)
        WHEN: Progress is updated with the 300% method
        THEN: The user sees encouraging patience message with percentage of 100%
        """
        # Simulate 150% of estimated time (50% of 100% complete)
        progress_window.update_progress_bar_300_pct(150)

        assert progress_window.progress_bar["value"] == 50
        assert progress_window.progress_bar["maximum"] == 100
        # Note: The exact message depends on translation, but should contain the percentage
        assert "50.0%" in progress_window.progress_label.cget("text")

    def test_calibration_that_reports_it_is_done_fills_the_progress_bar(self) -> None:
        """
        The end of the calibration is the end of the bar.

        GIVEN: The progress value that the IMU calibration reports when it is finished
        WHEN: The progress window shows it
        THEN: The bar is full, so the window and the calibration agree on the scale
        """
        window = MagicMock()

        ProgressWindow.update_progress_bar_300_pct(window, PROGRESS_DONE)

        window.update_progress_bar.assert_called_once_with(100, max_value=100)

    def test_user_only_sees_lazy_progress_window_when_progress_starts(self, lazy_progress_window) -> None:
        """
        User only sees progress window when actual progress begins (lazy loading).

        GIVEN: A progress window configured to show only when progress updates
        WHEN: Progress is first updated
        THEN: The window becomes visible at that point
        """
        # Initially window should not be shown
        assert not lazy_progress_window._shown  # pylint: disable=protected-access

        # First progress update should show the window
        lazy_progress_window.update_progress_bar(25, 100)

        assert lazy_progress_window._shown  # pylint: disable=protected-access
        assert lazy_progress_window.progress_bar["value"] == 25
        assert lazy_progress_window.progress_label.cget("text") == "Processing: 25/100"

    def test_user_sees_progress_window_handle_values_exceeding_maximum(self, progress_window) -> None:
        """
        User sees progress window handle edge cases gracefully.

        GIVEN: A progress update with value exceeding maximum
        WHEN: Such progress is reported
        THEN: The progress bar shows the actual value (allowing overflow visualization)
        """
        # Update with value exceeding maximum
        progress_window.update_progress_bar(150, 100)

        # Progress bar should show the actual value
        assert progress_window.progress_bar["value"] == 150
        assert progress_window.progress_bar["maximum"] == 100
        assert progress_window.progress_label.cget("text") == "Progress: 150/100"

    def test_user_sees_progress_window_resist_destroyed_window_updates(self, progress_window) -> None:
        """
        User sees progress window handle updates gracefully even if window is destroyed.

        GIVEN: A progress window that gets destroyed externally
        WHEN: Progress updates are attempted
        THEN: No errors occur and updates are safely ignored
        """
        # Manually destroy the window
        progress_window.progress_window.destroy()

        # Attempting to update should not raise errors
        progress_window.update_progress_bar(50, 100)

        # Window should remain destroyed
        assert not progress_window.progress_window.winfo_exists()

    def test_user_can_manually_close_progress_window(self, progress_window) -> None:
        """
        User can manually close the progress window if needed.

        GIVEN: A progress window is showing
        WHEN: The user manually closes it
        THEN: The window is properly destroyed
        """
        # Verify window exists initially
        assert progress_window.progress_window.winfo_exists()

        # Manually destroy
        progress_window.destroy()

        # Window should be destroyed
        assert not progress_window.progress_window.winfo_exists()

    def test_user_can_safely_destroy_progress_window_twice(self, progress_window) -> None:
        """
        User can safely destroy a progress window that has already been destroyed.

        GIVEN: A progress window that has already been destroyed
        WHEN: destroy() is called again
        THEN: No TclError is raised and window remains destroyed
        """
        # First destroy
        progress_window.destroy()
        assert not progress_window.progress_window.winfo_exists()

        # Second destroy should not raise
        progress_window.destroy()
        assert not progress_window.progress_window.winfo_exists()

    def test_user_sees_no_crash_when_progress_completes_then_destroys(self, progress_window) -> None:
        """
        User sees no crash when progress reaches 100% and destroy() is called after.

        GIVEN: A progress window that auto-destroys at 100% completion
        WHEN: destroy() is called again (as happens in FlightControllerConnectionProgress.__exit__)
        THEN: No TclError is raised and window remains destroyed
        """
        # Complete the task — this auto-destroys the Toplevel
        progress_window.update_progress_bar(100, 100)
        assert not progress_window.progress_window.winfo_exists()

        # Calling destroy again should not raise (simulates __exit__ cleanup)
        progress_window.destroy()
        assert not progress_window.progress_window.winfo_exists()

    def test_user_sees_progress_window_accept_toplevel_master(self, tk_root) -> None:
        """
        User sees progress window accept a Toplevel parent without a false error.

        GIVEN: A progress window is created with a Toplevel parent
        WHEN: The window is initialized
        THEN: Window creation continues without an error
        """
        parent = tk.Toplevel(tk_root)

        with (
            patch("ardupilot_methodic_configurator.frontend_tkinter_progress_window.logging_error") as mock_logging,
            patch("ardupilot_methodic_configurator.frontend_tkinter_base_window.BaseWindow.center_window"),
            patch("tkinter.Misc.wait_visibility"),
            patch("tkinter.Misc.update"),
            patch("tkinter.Misc.update_idletasks"),
        ):
            window = ProgressWindow(parent, title="Test Progress", message="Progress: {}/{}")

            mock_logging.assert_not_called()

            # Window should still be created
            assert window.progress_window.winfo_exists()

            window.destroy()
            parent.destroy()

    def test_user_sees_progress_window_handle_widget_update_errors(self, progress_window) -> None:
        """
        User sees progress window handle Tkinter errors during updates gracefully.

        GIVEN: A progress window that encounters Tkinter errors during updates
        WHEN: Progress updates fail due to widget errors
        THEN: Errors are logged but no exceptions are raised
        """
        # Raise from a widget operation shared by both rendering paths.
        progress_window.progress_label.config = MagicMock(side_effect=tk.TclError("Widget destroyed"))

        with patch("ardupilot_methodic_configurator.frontend_tkinter_progress_window.logging_error") as mock_logging:
            # This should not raise an exception
            progress_window.update_progress_bar(50, 100)

            # Verify error was logged
            mock_logging.assert_called_once()
            assert "Updating progress widgets" in mock_logging.call_args[0][0]

    @patch("ardupilot_methodic_configurator.frontend_tkinter_progress_window.is_macos_sequoia_or_older", new=lambda: False)
    def test_progress_updates_do_not_pump_user_events(self, progress_window) -> None:
        """
        Progress updates must use update_idletasks(), not update().

        GIVEN: A blocking I/O operation (param upload, FC connection, etc.) is
            running on the main thread and periodically calling
            update_progress_bar to refresh the bar.
        WHEN: The progress window is initialised and then updated.
        THEN: Only update_idletasks() is called on the progress bar. The
            full update() variant pumps the entire event queue and would
            re-dispatch user clicks that arrived during the blocking call,
            allowing reentrant button callbacks while the caller is still
            in the middle of upload/connection logic.
        """
        progress_window.progress_bar.update = MagicMock()
        progress_window.progress_bar.update_idletasks = MagicMock()

        progress_window.update_progress_bar(25, 100)

        progress_window.progress_bar.update.assert_not_called()
        progress_window.progress_bar.update_idletasks.assert_called_once()

    def test_user_sees_lazy_progress_window_raised_only_when_first_shown(self, lazy_progress_window: ProgressWindow) -> None:
        """
        A lazy progress window is raised once when it first becomes visible.

        GIVEN: A progress window initially hidden until it receives progress
        WHEN: Progress is updated multiple times
        THEN: The window is raised on its first update, but not on subsequent updates
        """
        with patch.object(lazy_progress_window.progress_window, "lift") as lift:
            lazy_progress_window.update_progress_bar(25, 100)
            lazy_progress_window.update_progress_bar(50, 100)

        lift.assert_called_once()
        assert lazy_progress_window.progress_bar["value"] == 50

    def test_user_sees_fc_init_progress_centered_on_screen_when_parent_is_withdrawn(self, tk_root) -> None:
        """
        User sees FC init progress window centered on screen when parent is withdrawn.

        GIVEN: A progress window created with a withdrawn parent (like FC connection progress)
        WHEN: The window is first shown via update_progress_bar
        THEN: Screen centering is used instead of parent-relative centering
        """
        tk_root.withdraw()

        with (
            patch(
                "ardupilot_methodic_configurator.frontend_tkinter_base_window.BaseWindow.center_window_on_screen"
            ) as mock_center_screen,
            patch(
                "ardupilot_methodic_configurator.frontend_tkinter_base_window.BaseWindow.center_window"
            ) as mock_center_parent,
            patch("tkinter.Misc.wait_visibility"),
            patch("tkinter.Misc.update"),
            patch("tkinter.Misc.update_idletasks"),
        ):
            window = ProgressWindow(
                tk_root,
                title="FC Init",
                message="Init: {}/{}",
                only_show_when_update_progress_called=True,
            )
            assert str(window.progress_window.transient()) == ""

            # Ignore any centering that may have happened during __init__
            mock_center_screen.reset_mock()
            mock_center_parent.reset_mock()

            # First time the window is actually shown via update_progress_bar
            window.update_progress_bar(10, 100)

            # Screen centering should be used exactly once, not parent-relative, when showing via update_progress_bar
            mock_center_screen.assert_called_once()
            mock_center_parent.assert_not_called()

            # The created progress window should be the one being centered
            args, _ = mock_center_screen.call_args
            assert window.progress_window in args

            with contextlib.suppress(Exception):
                window.destroy()

    def test_progress_window_falls_back_to_unit_scaling_on_dpi_detection_failure(self, tk_root) -> None:
        """
        Progress window uses 1.0 DPI scaling when winfo_fpixels raises TclError.

        GIVEN: A progress window is created in an environment where DPI detection fails
        WHEN: winfo_fpixels raises TclError inside the new DPI try/except block
        THEN: dpi_scaling_factor falls back to 1.0 and the window is created successfully
        """
        with (
            patch.object(tk.Toplevel, "winfo_fpixels", side_effect=tk.TclError("no display")),
            patch("ardupilot_methodic_configurator.frontend_tkinter_base_window.BaseWindow.center_window_on_screen"),
            patch("ardupilot_methodic_configurator.frontend_tkinter_base_window.BaseWindow.center_window"),
            patch("tkinter.Misc.wait_visibility"),
            patch("tkinter.Misc.update"),
            patch("tkinter.Misc.update_idletasks"),
        ):
            # Should not raise — except handler sets dpi_scaling_factor = 1.0
            window = ProgressWindow(
                tk_root,
                title="DPI Test",
                message="Test: {}/{}",
                width=300,
                height=80,
                only_show_when_update_progress_called=True,
            )

        # Window was created successfully with fallback scaling
        assert window is not None
        assert window.progress_window.winfo_exists()

        with contextlib.suppress(Exception):
            window.destroy()

    def test_already_shown_lazy_window_skips_deiconify_on_subsequent_updates(self, lazy_progress_window) -> None:
        """
        Already-shown lazy window skips deiconify/lift/center on subsequent updates.

        GIVEN: A lazy progress window that has already been shown by an initial update
        WHEN: update_progress_bar() is called a second time
        THEN: deiconify() and lift() are NOT called again
          AND: The progress bar value is still updated correctly (covers 119→123)
        """
        # First call shows the window (sets _shown=True)
        lazy_progress_window.update_progress_bar(10, 100)
        assert lazy_progress_window._shown  # pylint: disable=protected-access

        # Track calls from the second invocation onward
        lazy_progress_window.progress_window.deiconify = MagicMock()
        lazy_progress_window.progress_window.lift = MagicMock()

        # Second call: _shown=True AND only_show_when_update_progress_called=True
        # → neither if nor elif branch is taken (covers 119→123)
        lazy_progress_window.update_progress_bar(50, 100)

        lazy_progress_window.progress_window.deiconify.assert_not_called()
        lazy_progress_window.progress_window.lift.assert_not_called()
        assert lazy_progress_window.progress_bar["value"] == 50

    def test_update_progress_bar_does_nothing_when_progress_bar_is_none(self, progress_window) -> None:
        """
        update_progress_bar skips widget updates when progress_bar is None.

        GIVEN: A progress window whose progress_bar attribute has been set to None
        WHEN: update_progress_bar() is called
        THEN: No error is raised and widget state is unchanged (covers 123→exit)
        """
        # Force progress_bar to None so the safety-check guard fails (covers 123→exit)
        progress_window.progress_bar = None

        # Should not raise even though progress_bar is None
        progress_window.update_progress_bar(50, 100)


def test_user_sees_the_entire_download_label_at_the_required_popup_size(tk_root) -> None:
    """Given a two-line download label, the popup grows to fit both lines."""
    window = ProgressWindow(tk_root, "Downloading", "Downloaded {} of {} bytes")
    try:
        window.enable_transfer_progress()
        window.update_transfer_progress(TransferProgress(1024, 2048))
        window.progress_window.update_idletasks()
        label_bottom = window.progress_label.winfo_y() + window.progress_label.winfo_height()
        assert label_bottom <= window.progress_window.winfo_height()
    finally:
        window.destroy()


def test_sequoia_progress_defers_all_rendering(
    lazy_progress_window: ProgressWindow,  # pylint: disable=redefined-outer-name
) -> None:
    """Progress values change without entering either Tk event pump on older macOS."""
    window = lazy_progress_window
    window._is_aqua = True  # pylint: disable=protected-access
    with (
        patch("ardupilot_methodic_configurator.frontend_tkinter_progress_window.is_macos_sequoia_or_older", return_value=True),
        patch.object(window.progress_window, "update") as update,
        patch.object(window.progress_window, "update_idletasks") as idle,
        patch.object(window.progress_bar, "update_idletasks") as bar_idle,
    ):
        window.update_progress_bar(30, 100)
        assert window.progress_bar["value"] == 30
        update.assert_not_called()
        idle.assert_not_called()
        bar_idle.assert_not_called()


def test_closed_window_resources_are_collected_on_the_ui_thread_before_work_starts(
    progress_window: ProgressWindow,  # pylint: disable=redefined-outer-name
) -> None:
    """
    Starting background work safely releases resources left by a closed window.

    GIVEN: A closed window, variable and image remain in an unreachable reference cycle
    WHEN: The user starts a progress task
    THEN: All three are finalized on the UI thread before the worker starts
    """
    ui_thread = get_ident()
    cleanup_threads: list[tuple[str, int]] = []
    gc_was_enabled = gc.isenabled()
    gc.disable()
    try:
        closed_window = tk.Toplevel(progress_window.parent)
        closed_window.withdraw()
        variable = tk.StringVar(master=closed_window, value="Previous window")
        image = tk.PhotoImage(master=closed_window, width=1, height=1)
        cycle: list[object] = [closed_window, variable, image]
        cycle.append(cycle)
        finalize(closed_window, lambda: cleanup_threads.append(("window", get_ident())))
        finalize(variable, lambda: cleanup_threads.append(("variable", get_ident())))
        finalize(image, lambda: cleanup_threads.append(("image", get_ident())))
        closed_window.destroy()
        del cycle, closed_window, variable, image
        assert not cleanup_threads

        finalized_before_work, worker_thread = progress_window.run_task(lambda _report: (cleanup_threads.copy(), get_ident()))

        assert worker_thread != ui_thread
        assert sorted(finalized_before_work) == [("image", ui_thread), ("variable", ui_thread), ("window", ui_thread)]
    finally:
        gc.collect()
        if gc_was_enabled:
            gc.enable()


@pytest.mark.parametrize("fail_dialog", [False, True])
@pytest.mark.parametrize("fail_progress", [False, True])
def test_workflow_keeps_timers_dialogs_and_progress_on_the_ui_thread(
    tk_root: tk.Tk, monkeypatch: pytest.MonkeyPatch, fail_dialog: bool, fail_progress: bool
) -> None:
    """
    Interactive work yields to Tk while callbacks preserve their owning thread.

    GIVEN: A blocking workflow with many progress reports and a confirmation dialog
    WHEN: The workflow runs in a worker, including a possible dialog failure
    THEN: Timers run, callbacks stay on Tk, and the result or exception reaches the caller
    """
    callbacks = TkThreadCallbacks()
    monkeypatch.setattr(tk.Misc, "update", lambda _self: None)
    monkeypatch.setattr(tk.Misc, "update_idletasks", lambda _self: None)
    ui_thread = get_ident()
    heartbeat = Event()
    rendered: list[int] = []
    tk_root.after(0, heartbeat.set)

    def render(current: int, _total: int) -> None:
        assert get_ident() == ui_thread
        rendered.append(current)
        if fail_progress:
            message = "paint failed"
            raise ValueError(message)

    def confirm() -> bool:
        assert get_ident() == ui_thread
        assert rendered[-1] == 999
        if fail_dialog:
            message = "dialog failed"
            raise ValueError(message)
        return True

    report = callbacks.progress(render)

    def workflow() -> bool:
        assert get_ident() != ui_thread
        assert heartbeat.wait(2), "Tk must service timers while the worker waits"
        for current in range(1000):
            report(current, 1000)
        return callbacks.call(confirm)

    if fail_dialog:
        with pytest.raises(ValueError, match="dialog failed"):
            callbacks.run(tk_root, workflow)
    else:
        assert callbacks.run(tk_root, workflow)
    assert len(rendered) < 1000
