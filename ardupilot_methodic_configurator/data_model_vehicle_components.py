"""
Data model for vehicle components.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2024-2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

from collections.abc import Iterable
from copy import deepcopy
from dataclasses import dataclass
from enum import Enum, auto
from math import isfinite
from typing import Any

from jsonschema import ValidationError, validate

from ardupilot_methodic_configurator import _
from ardupilot_methodic_configurator.data_model_vehicle_components_base import ComponentData, ComponentPath, ComponentValue
from ardupilot_methodic_configurator.data_model_vehicle_components_display import ComponentDataModelDisplay
from ardupilot_methodic_configurator.data_model_vehicle_components_import import ComponentDataModelImport
from ardupilot_methodic_configurator.data_model_vehicle_components_templates import ComponentDataModelTemplates
from ardupilot_methodic_configurator.data_model_vehicle_components_validation import (
    ESC_CONTROL_PROTOCOL_PATH,
    ESC_CONTROL_TYPE_PATH,
    ESC_TELEMETRY_PROTOCOL_PATH,
    ESC_TELEMETRY_TYPE_PATH,
    ComponentDataModelValidation,
)

_ESC_CONTROL_FIELDS = (ESC_CONTROL_TYPE_PATH, ESC_CONTROL_PROTOCOL_PATH)
_EDIT_ORDER = {
    ESC_CONTROL_TYPE_PATH: 0,
    ESC_CONTROL_PROTOCOL_PATH: 1,
    ("Battery", "Specifications", "Chemistry"): 2,
    ESC_TELEMETRY_TYPE_PATH: 3,
}


def component_leaves(tree: ComponentData, path: ComponentPath = ()) -> dict[ComponentPath, Any]:
    """Index the values of a component tree by field path."""
    leaves: dict[ComponentPath, Any] = {}
    for key, value in tree.items():
        field = (*path, key)
        if isinstance(value, dict):
            leaves.update(component_leaves(value, field))
        else:
            leaves[field] = value
    return leaves


class ComponentEditProblem(Enum):
    """Reasons why a component edit proposal cannot be applied."""

    UNKNOWN_FIELD = auto()
    READ_ONLY_FIELD = auto()
    INVALID_NUMBER = auto()
    INVALID_CONFIGURATION = auto()


class ComponentEditError(ValueError):
    """A rejected proposal with domain details for the caller to present."""

    def __init__(self, problem: ComponentEditProblem, *, path: ComponentPath = (), errors: Iterable[str] = ()) -> None:
        super().__init__(problem.name)
        self.problem = problem
        self.path = path
        self.errors = list(errors)


@dataclass(frozen=True)
class ComponentFieldChange:
    """One changed field, including changes made by dependent-field rules."""

    path: ComponentPath
    old: Any
    new: Any


@dataclass(frozen=True)
class ComponentEditProposal:
    """A validated candidate and the changes the user will see if it is applied."""

    components: ComponentData
    changes: list[ComponentFieldChange]


class ComponentDataModel(
    ComponentDataModelValidation, ComponentDataModelImport, ComponentDataModelTemplates, ComponentDataModelDisplay
):
    """
    Handle vehicle component data operations.

    Combines base data model functionality with FC data import,
    component template handling, display logic, and data validation.
    """

    def prepare_component_edits(self, edits: Iterable[tuple[ComponentPath, ComponentValue]]) -> ComponentEditProposal:
        """Stage and validate the whole batch without changing this model."""
        candidate = deepcopy(self)
        return ComponentDataModel._stage_component_edits(candidate, edits)

    def _stage_component_edits(self, edits: Iterable[tuple[ComponentPath, ComponentValue]]) -> ComponentEditProposal:
        original = component_leaves(self.get_all_components())
        # Control Type precedes control Protocol, and both precede the telemetry they govern.
        # Chemistry sets voltage defaults before any explicit threshold edits.
        ordered = sorted(edits, key=lambda edit: _EDIT_ORDER.get(edit[0], len(_EDIT_ORDER)))
        edited_paths = {path for path, _value in ordered}
        for path, value in ordered:
            if path in _ESC_CONTROL_FIELDS:
                self._apply_component_edit(path, value, original)
        if any(path in edited_paths for path in _ESC_CONTROL_FIELDS):
            if ESC_CONTROL_PROTOCOL_PATH not in edited_paths:
                self._select_sole_component_choice(ESC_CONTROL_PROTOCOL_PATH)
            self.reconcile_esc_telemetry()
        for path, value in ordered:
            if path not in _ESC_CONTROL_FIELDS:
                self._apply_component_edit(path, value, original)
        if ESC_TELEMETRY_TYPE_PATH in edited_paths and ESC_TELEMETRY_PROTOCOL_PATH not in edited_paths:
            self._select_sole_component_choice(ESC_TELEMETRY_PROTOCOL_PATH)

        components = self.get_all_components()
        proposed = component_leaves(components)
        try:
            validate(instance=self._data, schema=self.schema.schema)
        except ValidationError as error:
            raise ComponentEditError(
                ComponentEditProblem.INVALID_CONFIGURATION, errors=[f"{_('Validation error')}: {error.message}"]
            ) from error
        valid, errors = self.validate_all_data(
            {path: str(value) for path, value in proposed.items()}, check_port_conflicts=False
        )
        if not valid:
            raise ComponentEditError(ComponentEditProblem.INVALID_CONFIGURATION, errors=errors)
        return ComponentEditProposal(
            components,
            [
                ComponentFieldChange(path, original.get(path), value)
                for path, value in proposed.items()
                if path not in original or original[path] != value
            ],
        )

    def _apply_component_edit(self, path: ComponentPath, value: ComponentValue, original: dict[ComponentPath, Any]) -> None:
        if path not in original:
            raise ComponentEditError(ComponentEditProblem.UNKNOWN_FIELD, path=path)
        if not self.is_component_field_editable(path):
            raise ComponentEditError(ComponentEditProblem.READ_ONLY_FIELD, path=path)
        datatype = self._get_component_datatype(path) or type(original[path])
        if datatype in (int, float):
            try:
                number = float(value)
            except (TypeError, ValueError, OverflowError) as exc:
                raise ComponentEditError(ComponentEditProblem.INVALID_NUMBER, path=path) from exc
            if not isfinite(number) or (datatype is int and not number.is_integer()):
                raise ComponentEditError(ComponentEditProblem.INVALID_NUMBER, path=path)
            value = int(number) if datatype is int else number
        self.set_component_value(path, value)
