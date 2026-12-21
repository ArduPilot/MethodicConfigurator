"""
Select configuration step shortcuts and retain an accepted continuation.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2024-2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

from ardupilot_methodic_configurator import _

if TYPE_CHECKING:
    from collections.abc import Callable

    from ardupilot_methodic_configurator.backend_filesystem import LocalFilesystem
    from ardupilot_methodic_configurator.backend_filesystem_configuration_steps import JumpWithContinuation


@dataclass(frozen=True)
class _Continuation:
    """The intermediate stop and final destination of an accepted shortcut."""

    stop: str
    destination: str


class ConfigurationStepShortcuts:
    """Resolve shortcuts for a project and remember the route the user took."""

    def __init__(self, filesystem: LocalFilesystem) -> None:
        self._filesystem = filesystem
        self._continuation: _Continuation | None = None

    def select(self, selected_file: str, confirm: Callable[[str, str], bool], *, automatic: bool) -> str:
        """Return the chosen file, preserving an accepted route when its stop is reloaded."""
        if self._continuation is not None and selected_file == self._continuation.stop:
            return selected_file
        self._continuation = None
        for destination, option in self._available_options(selected_file).items():
            message = option if isinstance(option, str) else option["message"]
            if automatic or confirm(
                _("Skip some steps?"), _(message) if message else _("Skip to {dest_file}?").format(dest_file=destination)
            ):
                if isinstance(option, dict):
                    self._continuation = _Continuation(destination, option["continue_to"])
                return destination
        return selected_file

    def continuation_after(self, current_file: str) -> str | None:
        """Return the next file on the accepted route if the intermediate stop is active."""
        route = self._continuation
        if route is not None and current_file == route.stop and route.destination in self._filesystem.file_parameters:
            return route.destination
        return None

    def _available_options(self, selected_file: str) -> dict[str, str | JumpWithContinuation]:
        """Resolve the branch and keep only routes the project can follow."""
        files = self._filesystem.file_parameters
        options: dict[str, str | JumpWithContinuation] = {}
        variables = self._filesystem.get_eval_variables()
        for dest_file, option in self._filesystem.jump_possible(selected_file, variables, files).items():
            if isinstance(option, dict):
                # Both stops must exist and advance through the sequence. A substitute step
                # would lose the continuation and the route described in the prompt.
                destination = option["continue_to"]
                if dest_file in files and destination in files and selected_file < dest_file < destination:
                    options[dest_file] = option
                continue
            if dest_file in files:
                options[dest_file] = option
                continue
            # A project created before the destination step existed does not have its file. Use the
            # next file instead, without the message, because the message names the missing file.
            next_file = min((name for name in files if name > dest_file), default=None)
            if next_file is not None:
                options[next_file] = ""
        return options
