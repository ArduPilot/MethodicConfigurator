"""
Track upload choices for one configuration step or external file.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

from collections.abc import Iterable, Mapping

from ardupilot_methodic_configurator.data_model_ardupilot_parameter import ArduPilotParameter


class UploadSelection:
    """Keep individual and bulk choices across filters and incremental rendering."""

    def __init__(self) -> None:
        self._choices: dict[str, bool] = {}
        self.bulk_selected: bool | None = None

    def reset(self) -> None:
        self._choices.clear()
        self.bulk_selected = None

    def follow_rename(self, old: str, new: str) -> None:
        """Move the explicit choice with its row."""
        if old in self._choices:
            self._choices[new] = self._choices.pop(old)

    def forget(self, name: str) -> None:
        self._choices.pop(name, None)

    def set(self, name: str, *, selected: bool) -> None:
        self._choices[name] = selected

    def set_all(self, names: Iterable[str], *, selected: bool) -> None:
        self.bulk_selected = selected
        self._choices = dict.fromkeys(names, selected)

    def is_selectable(self, param: ArduPilotParameter | None, fc_connected: bool, *, external: bool = False) -> bool:
        return fc_connected and not (external and param is not None and param.is_readonly)

    def get(self, name: str, param: ArduPilotParameter | None, fc_connected: bool, *, external: bool = False) -> bool:
        if not self.is_selectable(param, fc_connected, external=external):
            return False
        default = self.bulk_selected
        if default is None:
            default = not external or param is None or param.is_different_from_fc or not param.has_fc_value
        return self._choices.get(name, default)

    def selected_names(
        self, params: Mapping[str, ArduPilotParameter], fc_connected: bool, *, external: bool = False
    ) -> list[str]:
        return [name for name, param in params.items() if self.get(name, param, fc_connected, external=external)]
