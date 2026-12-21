"""
Check for cancellation at the boundaries of synchronous processing stages.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

from collections.abc import Callable, Generator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from typing import ParamSpec, TypeVar

P = ParamSpec("P")
T = TypeVar("T")


@dataclass(frozen=True, slots=True)
class StageRunner:
    """Run a stage only while its caller still wants the result."""

    check: Callable[[], None]

    def run(self, action: Callable[P, T], /, *args: P.args, **kwargs: P.kwargs) -> T:
        self.check()
        result = action(*args, **kwargs)
        self.check()
        return result


_UNINTERRUPTED = StageRunner(lambda: None)
_stages = ContextVar("stages", default=_UNINTERRUPTED)


def current_stages() -> StageRunner:
    """Nested analysis and metadata calls share the current worker's cancellation checks."""
    return _stages.get()


@contextmanager
def cancellable_stages(check: Callable[[], None]) -> Generator[StageRunner]:
    """Install a runner inside the worker, restoring the previous scope even on failure."""
    runner = StageRunner(check)
    token = _stages.set(runner)
    try:
        yield runner
    finally:
        _stages.reset(token)
