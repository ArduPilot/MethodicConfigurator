#!/usr/bin/env python3
"""
Shared plugin fixtures and mutation-run ordering for fast domain assertions.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

import tkinter as tk
from collections.abc import Callable, Generator
from os import getenv
from types import SimpleNamespace
from typing import TYPE_CHECKING, cast
from unittest.mock import MagicMock

import pytest

from ardupilot_methodic_configurator.data_model_ardupilot_parameter import ArduPilotParameter
from ardupilot_methodic_configurator.data_model_par_dict import Par
from ardupilot_methodic_configurator.data_model_parameter_editor import ParameterEditor, ParameterValueUpdateStatus
from ardupilot_methodic_configurator.frontend_tkinter_parameter_editor import ParameterEditorWindow
from ardupilot_methodic_configurator.plugins.frontend_tkinter_battery_monitor import BatteryMonitorView

if TYPE_CHECKING:
    from ardupilot_methodic_configurator.plugins.plugin_protocol import PluginView


@pytest.fixture
def cleanup_battery_monitor_views(request: pytest.FixtureRequest) -> Generator[None, None, None]:
    """Release battery views and timers created by one test on the shared Tk root."""
    if "tk_root" not in request.fixturenames:
        yield
        return

    root = cast("tk.Tk", request.getfixturevalue("tk_root"))
    initial_children = tuple(root.winfo_children())

    def periodic_timer_ids() -> set[str]:
        return {
            str(timer_id)
            for timer_id in root.tk.call("after", "info")
            if "_periodic_update" in str(root.tk.call("after", "info", timer_id)[0])
        }

    initial_timers = periodic_timer_ids()

    yield
    for child in tuple(root.winfo_children()):
        if child not in initial_children and isinstance(child, BatteryMonitorView):
            child.destroy()
    for timer_id in periodic_timer_ids() - initial_timers:
        root.after_cancel(timer_id)
    assert tuple(root.winfo_children()) == initial_children
    assert periodic_timer_ids() == initial_timers


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Fail on direct domain assertions before exercising Tk callers during mutation runs."""
    if getenv("MUTANT_UNDER_TEST"):
        items.sort(
            key=lambda item: "frontend" in item.path.name or any(name in item.fixturenames for name in ("root", "tk_root"))
        )


@pytest.fixture
def pause_polling_plugin_for_recovery() -> Callable[[tk.Misc], Callable[[], None]]:
    """Exercise the real editor gate and require cancellation of every view-owned Tk timer."""

    def pause(view: tk.Misc) -> Callable[[], None]:
        editor = object.__new__(ParameterEditorWindow)
        editor.current_plugin_view = cast("PluginView", view)
        editor.root = view.winfo_toplevel()
        resume = editor._pause_connection_plugin()  # pylint: disable=protected-access
        assert callable(resume)
        for timer_id in view.tk.call("after", "info"):
            command = view.tk.call("after", "info", timer_id)[0]
            assert command not in (view._tclCommands or [])  # pylint: disable=protected-access
        return resume

    return pause


@pytest.fixture
def fire_tk_timer() -> Callable[[tk.Misc, str], None]:
    """Run one real scheduled callback deterministically without rendering a Tk event loop."""

    def fire(view: tk.Misc, timer_id: str) -> None:
        command = view.tk.call("after", "info", timer_id)[0]
        view.tk.call("after", "cancel", timer_id)
        view.tk.eval(command)

    return fire


@pytest.fixture
def rc_controller() -> MagicMock:
    """Provide a selected controller with RC stream requests and transport I/O mocked."""
    controller = MagicMock()
    controller.info.system_id = "1"
    controller.info.component_id = "1"
    controller.master.target_system = 1
    controller.master.target_component = 0
    controller.master.recv_match.return_value = None
    controller.request_rc_receiver_messages.return_value = (True, "")
    controller.fc_parameters = {}
    return controller


@pytest.fixture
def rc_staging_context(rc_controller: MagicMock) -> tuple[MagicMock, ParameterEditor]:  # pylint: disable=redefined-outer-name
    """Use real parameter objects and editor APIs; mock only filesystem and FC I/O."""
    controller = rc_controller
    # pylint: disable=duplicate-code
    controller.fc_parameters = {
        "RCMAP_ROLL": 1.0,
        "RCMAP_PITCH": 2.0,
        "RCMAP_THROTTLE": 3.0,
        "RCMAP_YAW": 4.0,
        "FLTMODE_CH": 5.0,
        "ARMING_RUDDER": 2.0,
    }
    # pylint: enable=duplicate-code
    for channel in range(1, 17):
        for suffix, value in (("MIN", 1000.0), ("MAX", 2000.0), ("TRIM", 1500.0)):
            controller.fc_parameters[f"RC{channel}_{suffix}"] = value
        controller.fc_parameters[f"RC{channel}_OPTION"] = 0.0
    filesystem = MagicMock()
    filesystem.get_eval_variables.return_value = {}
    option_choices = {"0": "Disabled", "6": "AutoTune", "17": "AutoTune", "300": "QuickTune"}
    filesystem.doc_dict = {f"RC{channel}_OPTION": {"values": option_choices} for channel in range(1, 17)}
    filesystem.param_default_dict = {}
    filesystem.file_parameters = {}
    filesystem.forced_parameters = {}
    filesystem.derived_parameters = {}
    editor = ParameterEditor("07_remote_controller_controller.param", controller, filesystem)
    editor.current_step_parameters = {
        name: ArduPilotParameter(
            name,
            Par(value, "Existing reason"),
            metadata={"values": option_choices} if name.endswith("_OPTION") else None,
            fc_value=value,
        )
        for name, value in controller.fc_parameters.items()
        if name != "RC11_OPTION"
    }
    return controller, editor


class StagedParameter:  # pylint: disable=too-few-public-methods
    """A parameter in the configuration step being edited, as plugins see it."""

    def __init__(self, value: float, change_reason: str = "") -> None:
        self.value = value
        self.change_reason = change_reason

    def get_new_value(self) -> float:
        return self.value


@pytest.fixture
def staging_editor_factory() -> Callable[..., SimpleNamespace]:
    """Build a parameter editor stand-in that stages values like the real editor."""

    def create(*, fc_parameters: dict[str, float] | None = None, staged: dict[str, float] | None = None) -> SimpleNamespace:
        current_step = {name: StagedParameter(value) for name, value in (staged or {}).items()}

        def add_parameter(name: str) -> bool:
            current_step[name] = StagedParameter(0)
            return True

        def update_value(name: str, value: str) -> SimpleNamespace:
            current_step[name].value = float(value)
            return SimpleNamespace(status=ParameterValueUpdateStatus.UPDATED)

        def set_reason(name: str, reason: str) -> bool:
            current_step[name].change_reason = reason
            return True

        return SimpleNamespace(
            fc_parameters=fc_parameters or {},
            current_step_parameters=current_step,
            add_parameter_to_current_file=MagicMock(side_effect=add_parameter),
            update_parameter_value=MagicMock(side_effect=update_value),
            set_change_reason=MagicMock(side_effect=set_reason),
        )

    return create
