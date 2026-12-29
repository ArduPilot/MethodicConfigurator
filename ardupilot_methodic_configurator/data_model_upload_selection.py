"""
Track upload choices for one configuration step or external file.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

from collections.abc import Collection, Iterable, Mapping
from typing import Literal

from ardupilot_methodic_configurator.data_model_ardupilot_parameter import ArduPilotParameter


class UploadSelection:
    """Keep individual and bulk choices across filters and incremental rendering."""

    def __init__(self) -> None:
        # None holds the active protocol's choice while no serial port is selected.
        self._choices: dict[str | None, bool] = {}
        self._bulk_selected: bool | None = None

    def reset(self) -> None:
        self._choices.clear()
        self._bulk_selected = None

    def follow_rename(self, old: str | None, new: str | None) -> None:
        """Move the row's choice, including the default, replacing any previous destination choice."""
        if old in self._choices:
            self._choices[new] = self._choices.pop(old)
        else:
            self._choices.pop(new, None)

    def forget(self, name: str) -> None:
        self._choices.pop(name, None)

    def set(self, name: str, *, selected: bool) -> None:
        self._choices[name] = selected

    def set_all(self, names: Iterable[str], *, selected: bool) -> None:
        self._bulk_selected = selected
        self._choices = dict.fromkeys(names, selected)

    def toggle_all(self, names: Iterable[str]) -> None:
        """Reverse the last bulk choice, clearing the initial selection on the first click."""
        self.set_all(names, selected=self._bulk_selected is False)

    def select_writable(
        self, params: Mapping[str, ArduPilotParameter], choice: Literal["all", "none", "different_from_fc"]
    ) -> None:
        """Apply an assistant's bulk choice and remember which way the Upload header should toggle."""
        self._choices = {
            name: not param.is_readonly and (choice == "all" or (choice == "different_from_fc" and param.is_different_from_fc))
            for name, param in params.items()
        }
        self._bulk_selected = any(self._choices.values())

    def is_selectable(self, param: ArduPilotParameter | None, fc_connected: bool, *, external: bool = False) -> bool:
        return fc_connected and not (external and param is not None and param.is_readonly)

    def get(self, name: str, param: ArduPilotParameter | None, fc_connected: bool, *, external: bool = False) -> bool:
        if not self.is_selectable(param, fc_connected, external=external):
            return False
        default = self._bulk_selected
        if default is None:
            default = not external or param is None or param.is_different_from_fc or not param.has_fc_value
        return self._choices.get(name, default)

    def selected_names(
        self,
        params: Mapping[str, ArduPilotParameter],
        fc_connected: bool,
        *,
        visible_names: Collection[str] | None = None,
        simple: bool = False,
        external: bool = False,
    ) -> list[str]:
        """Resolve the next upload without changing remembered choices for hidden rows."""
        if simple and not external:
            return list(params)
        return [
            name
            for name, param in params.items()
            if (visible_names is None or name in visible_names) and self.get(name, param, fc_connected, external=external)
        ]
