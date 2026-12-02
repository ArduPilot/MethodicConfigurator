"""
Coordinate parameter editor step changes and their deferred presentation.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from collections.abc import Callable

    from ardupilot_methodic_configurator.data_model_parameter_editor import AskConfirmationCallback


@dataclass(frozen=True, slots=True)
class StepChange:
    """One step selection and the guard that must hold until it is applied."""

    filename: str
    forced: bool = False
    before_switch: Callable[[], None] | None = None
    allow_auto_skip: bool = True


@dataclass(frozen=True, slots=True)
class _StepArrival:
    filename: str
    allow_auto_skip: bool


class StepNavigation:
    """Save the outgoing step once and finish presenting the resulting step after its probe."""

    def __init__(self) -> None:
        self._arrival: _StepArrival | None = None

    def change(
        self,
        request: StepChange,
        *,
        save: Callable[[AskConfirmationCallback], None],
        ask_confirmation: AskConfirmationCallback,
        switch: Callable[[StepChange], tuple[str, bool]] | None,
    ) -> tuple[str, bool]:
        """Offer to save only when switching steps; the switch checks the guard at commit."""
        guard = request.before_switch

        def confirm_save(title: str, message: str) -> bool:
            answer = ask_confirmation(title, message)
            if guard is not None:
                guard()
            return answer

        if switch is not None:
            save(confirm_save if guard is not None else ask_confirmation)
        if guard is not None:
            guard()
        if switch is None:
            return request.filename, True
        filename, should_continue = switch(request)
        if should_continue:
            self._arrival = _StepArrival(filename, request.allow_auto_skip)
        return filename, should_continue

    def finish(
        self,
        current_file: str,
        *,
        render: Callable[[], None],
        render_without_skipping: Callable[[], None],
        show_instructions: Callable[[str], None],
    ) -> None:
        """Render the active step and show its instructions if rendering stayed there."""
        arrival = self._arrival
        if arrival is None or arrival.filename != current_file:
            self._arrival = None
            render()
            return
        if arrival.allow_auto_skip:
            render()
        else:
            render_without_skipping()
        # Rendering may synchronously skip to another step and start or finish its own arrival.
        if self._arrival is arrival:
            self._arrival = None
            show_instructions(arrival.filename)
