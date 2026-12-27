"""
Inspect projects and stage parameter and component changes for the active editor.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

import json
import re
from collections.abc import Callable, Iterable, Iterator
from dataclasses import asdict
from fnmatch import fnmatchcase
from itertools import groupby, islice
from math import isfinite
from pathlib import Path
from typing import Annotated, Any, Literal

from pydantic import BaseModel, ConfigDict, Field

from ardupilot_methodic_configurator import _, __version__
from ardupilot_methodic_configurator.data_model_ardupilot_parameter import ArduPilotParameter, BitmaskHelper
from ardupilot_methodic_configurator.data_model_configuration_step import parameter_without_serial_metadata
from ardupilot_methodic_configurator.data_model_mcp_dto import McpErrorCode, McpRequestError, to_jsonable
from ardupilot_methodic_configurator.data_model_par_dict import MANUAL_OVERRIDE_PREFIX
from ardupilot_methodic_configurator.data_model_parameter_editor import (
    InvalidParameterNameError,
    OperationNotPossibleError,
    ParameterEditor,
    ParameterValueUpdateStatus,
)
from ardupilot_methodic_configurator.data_model_step_validation import derived_parameter_issues, parameter_issues
from ardupilot_methodic_configurator.data_model_vehicle_components import (
    ComponentEditError,
    ComponentEditProblem,
    component_leaves,
)
from ardupilot_methodic_configurator.log_analysis.data_model_tuning_report import load_tuning_report

Result = dict[str, Any]
MIN_LIMIT = 1
MAX_LIMIT = 200
# Publish the bounds while letting the service return structured LIMIT_EXCEEDED errors.
PageLimit = Annotated[int, Field(json_schema_extra={"minimum": MIN_LIMIT, "maximum": MAX_LIMIT})]


class ValueChange(BaseModel):
    """A staged parameter value and optional change reason."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    name: str
    value: str | float | list[int | str]
    change_reason: str | None = Field(default=None, max_length=500)
    allow_out_of_range: bool = False


class ReasonChange(BaseModel):
    """A replacement change reason for one parameter."""

    name: str
    reason: str = Field(max_length=500)


class ComponentChange(BaseModel):
    """A replacement value for a vehicle component field."""

    model_config = ConfigDict(extra="forbid", allow_inf_nan=False)
    path: list[str] = Field(min_length=1, max_length=8)
    value: str | bool | int | float


class UsecaseChange(BaseModel):
    """One free-text vehicle usecase field update."""

    model_config = ConfigDict(extra="forbid")
    name: str
    value: str = Field(max_length=4000)


def bounded(items: Iterable[Any], limit: int) -> list[Any]:
    result = list(items)
    if len(result) > limit:
        raise McpRequestError(McpErrorCode.LIMIT_EXCEEDED, f"At most {limit} items are allowed.")
    return result


def normalized(name: str) -> str:
    name = name.upper()
    if not re.fullmatch(r"[A-Z][A-Z0-9_]{0,15}", name):
        raise McpRequestError(McpErrorCode.INVALID_VALUE, "Invalid ArduPilot parameter name.")
    return name


def expand(names: list[str], available: Iterable[str], limit: int) -> list[str]:
    universe = sorted(available)
    found: dict[str, None] = {}
    for raw in bounded(names, limit):
        pattern = raw.upper()
        if "*" in pattern or "?" in pattern:
            if not re.fullmatch(r"[A-Z0-9_*?]{1,16}", pattern):
                raise McpRequestError(McpErrorCode.INVALID_VALUE, "Invalid parameter pattern.")
            found.update(dict.fromkeys(name for name in universe if fnmatchcase(name, pattern)))
        else:
            found[normalized(pattern)] = None
    return bounded(found, limit)


def _component_edit_error(exc: ComponentEditError) -> McpRequestError:
    code, message = {
        ComponentEditProblem.UNKNOWN_FIELD: (McpErrorCode.COMPONENT_PATH_NOT_FOUND, "Unknown component field."),
        ComponentEditProblem.READ_ONLY_FIELD: (
            McpErrorCode.PARAMETER_NOT_EDITABLE,
            "Field is supplied by the controller or another field.",
        ),
        ComponentEditProblem.INVALID_NUMBER: (McpErrorCode.INVALID_VALUE, "A valid number is required."),
        ComponentEditProblem.INVALID_CONFIGURATION: (McpErrorCode.INVALID_VALUE, "Component validation failed."),
    }[exc.problem]
    details = {"path": exc.path} if exc.path else {"errors": exc.errors}
    return McpRequestError(code, message, **details)


class AmcMcpServices:  # pylint: disable=too-many-public-methods
    """Use one active editor and the same domain operations as the GUI."""

    def __init__(
        self,
        editor: ParameterEditor,
        confirm: Callable[[str, str], None],
        gui_complexity: str,
        *,
        check_request: Callable[[], None] | None = None,
    ) -> None:
        self.editor = editor
        self.confirm = confirm
        self.gui_complexity = gui_complexity
        self._check_request = check_request
        self.presence_check_pending: Callable[[], bool] = lambda: False
        self.upload_names: Callable[[], Iterable[str]] = self._selected_names
        self.apply_components: Callable[[dict], bool | None] = self._apply_components

    def _apply_components(self, components: dict) -> bool | None:
        """Apply validated data and recalculate the step, retaining pending edits."""
        changed = self.editor.update_vehicle_components(components)
        if changed:
            self.editor.rebuild_current_step_parameters()
        return changed

    def check_step(self, expected_step: str) -> None:
        if self._check_request is not None:
            self._check_request()
        if expected_step != self.editor.current_file:
            raise McpRequestError(McpErrorCode.STEP_CHANGED, "The user changed steps.", current_step=self.editor.current_file)

    def amc_get_status(self) -> Result:
        """Get the current editor, configuration step and controller connection status."""
        ed = self.editor
        return {
            "ok": True,
            "amc_version": __version__,
            "mcp_api_version": 1,
            "editor_active": True,
            **ed.project_identity(),
            "current_step": ed.current_file,
            "phase": ed.get_phase_for_step(ed.current_file),
            "step_count": len(ed.parameter_files()),
            "step_number": self._step_number(ed.current_file),
            "gui_complexity": self.gui_complexity,
            "upload_column_visible": self.gui_complexity != "simple",
            "fc": {
                "link_connected": ed.is_fc_link_connected,
                "parameters_downloaded": ed.is_fc_connected,
                "vehicle_type": ed.connected_vehicle_type,
                "mavftp_supported": ed.is_mavftp_supported,
                "firmware_version": ed.flight_controller.info.flight_sw_version or None,
                "board": ed.flight_controller.info.firmware_type or None,
            },
            "has_unsaved_changes": ed.has_unsaved_changes() or ed.has_unsaved_component_changes(),
        }

    @staticmethod
    def _step_number(filename: str) -> int | None:
        return int(filename[:2]) if filename[:2].isdigit() else None

    def _doc(self, name: str) -> Result | None:
        meta = self.editor.get_parameter_metadata(name)
        if not meta:
            return None
        description = meta.get("documentation", "")
        return {
            "human_name": meta.get("humanName", ""),
            "description": " ".join(description) if isinstance(description, list) else description,
            "fields": meta.get("fields", {}),
            "unit": meta.get("unit", ""),
            "unit_tooltip": meta.get("unit_tooltip", ""),
            "min": meta.get("min"),
            "max": meta.get("max"),
            "choices": meta.get("values", {}),
            "bitmask": meta.get("Bitmask", {}),
            "reboot_required": self.editor.parameter_requires_reboot(name),
            "readonly": meta.get("ReadOnly", False),
            "calibration": meta.get("Calibration", False),
            "default_value": self.editor.get_parameter_default(name),
        }

    def amc_get_parameter_documentation(self, names: list[str]) -> Result:
        """Read local firmware enum choices, bitmasks, defaults, ranges and units by name or wildcard."""
        return {
            "ok": True,
            "parameters": {name: self._doc(name) for name in expand(names, self.editor.documented_parameter_names(), 200)},
        }

    def amc_get_param_info(self, name: str) -> Result:
        """Read local parameter metadata. Use SERIAL_PROTOCOL to list the documented per-port protocol parameters."""
        name = normalized(name)
        if name == "SERIAL_PROTOCOL":
            ports = {
                port: {
                    **(self._doc(port) or {}),
                    "in_fc_cache": port in self.editor.fc_parameters,
                }
                for port in sorted(self.editor.documented_parameter_names())
                if re.fullmatch(r"SERIAL\d+_PROTOCOL", port)
            }
            if ports:
                return {"ok": True, "name": name, "parameters": ports}
        doc = self._doc(name)
        default = self.editor.get_parameter_default(name)
        if doc is None and default is None:
            raise McpRequestError(McpErrorCode.PARAMETER_NOT_FOUND, "No local metadata for this parameter.", name=name)
        return {"ok": True, "name": name, **(doc or {"default_value": default})}

    def amc_get_firmware_defaults(self, names: list[str] | None = None, offset: int = 0, limit: PageLimit = 50) -> Result:
        """Read the project's loaded 00_default.param values by name, wildcard, or page."""
        available = self.editor.parameter_default_names()
        requested = expand(names, available, 200) if names is not None else sorted(available)
        result = self._page(
            ({"name": name, "value": self.editor.get_parameter_default(name)} for name in requested), offset, limit
        )
        return {**result, "source": "00_default.param", "available": bool(available)}

    def amc_search_parameters(self, query: str, limit: PageLimit = 50) -> Result:
        """Find parameters by name or documented human-readable name."""
        if not MIN_LIMIT <= limit <= MAX_LIMIT:
            raise McpRequestError(McpErrorCode.LIMIT_EXCEEDED, f"Limit must be between {MIN_LIMIT} and {MAX_LIMIT}.")
        ed = self.editor
        matches: list[Result] = []
        needle = query.casefold()
        for name in sorted(set(ed.documented_parameter_names()) | ed.fc_parameters.keys() | ed.current_step_parameters.keys()):
            human = ed.get_parameter_metadata(name).get("humanName", "")
            if needle in name.casefold() or needle in human.casefold():
                if len(matches) == limit:
                    return {"ok": True, "parameters": matches, "truncated": True}
                matches.append(
                    {
                        "name": name,
                        "human_name": human,
                        "in_current_step": name in ed.current_step_parameters,
                        "fc_value": ed.fc_parameters.get(name),
                    }
                )
        return {"ok": True, "parameters": matches, "truncated": False}

    def _value_text(self, name: str, value: float | None) -> str | None:
        if value is None:
            return None
        text = format(value, ".6f").rstrip("0").rstrip(".")
        metadata = self.editor.get_parameter_metadata(name)
        bits = metadata.get("Bitmask", {})
        if bits and isfinite(value):
            checked = BitmaskHelper.get_checked_keys(int(value), bits)
            return ", ".join(label for bit, label in bits.items() if int(bit) in checked) or text
        return str(metadata.get("values", {}).get(text, text))

    def _audit_fields(self, p: ArduPilotParameter) -> Result:
        source = "step_file"
        if p.is_manual_override:
            source = "manual_override"
        elif p.is_forced:
            source = "forced"
        elif p.is_derived:
            source = "derived"
        elif self.editor.is_current_parameter_dirty(p):
            source = "editor"
        return {
            "name": p.name,
            "value": p.get_new_value(),
            "reason": p.change_reason.strip() or None,
            "source": source,
            "is_calibration": p.is_calibration,
            "fc_value": self.editor.fc_parameters.get(p.name),
            "differs_from_fc": p.is_different_from_fc if p.has_fc_value else None,
        }

    def _info(self, p: ArduPilotParameter, docs: bool, *, upload_names: set[str] | None = None) -> Result:
        ed = self.editor
        choices = p.choices_dict or {}
        # Mutation responses precede the table refresh, so newly added rows have no widgets yet.
        selected = (
            p.name in upload_names
            if upload_names is not None
            else (self.gui_complexity == "simple" or ed.upload_selection.get(p.name, p, ed.is_fc_connected))
        )
        reboot = ed.parameter_requires_reboot(p.name)
        result = {
            key: getattr(p, key)
            for key in (
                "is_different_from_fc",
                "change_reason",
                "is_forced",
                "is_derived",
                "is_manual_override",
                "is_editable",
                "is_readonly",
                "unit",
                "value_on_file",
            )
        }
        result.update(
            self._audit_fields(p),
            is_dirty=ed.is_current_parameter_dirty(p),
            new_value=p.get_new_value(),
            new_value_text=self._value_text(p.name, p.get_new_value()),
            fc_value_text=self._value_text(p.name, ed.fc_parameters.get(p.name)),
            default_value=ed.get_parameter_default(p.name),
            upload_selected=selected,
            upload_selectable=ed.is_fc_connected and not p.is_readonly,
            min=p.min_value,
            max=p.max_value,
            choices=choices,
            choices_are_presets=bool(choices and not p.has_discrete_choices),
            bitmask=p.bitmask_dict,
            reboot_required=reboot,
            warnings=[
                i["message"]
                for i in parameter_issues(
                    p,
                    absent_from_fc=ed.is_parameter_confirmed_absent_from_fc(p.name),
                    selected=selected,
                    reboot=reboot,
                    explicitly_added=ed.is_parameter_explicitly_added(p.name),
                )
            ],
        )
        if docs:
            result["documentation"] = self._doc(p.name)
        return result

    def amc_get_step_parameters(
        self,
        names: list[str] | None = None,
        only_dirty: bool = False,
        only_different_from_fc: bool = False,
        include_docs: bool = False,
    ) -> Result:
        """Read staged values, reasons and selection. Compare to cached FC values, which may be stale."""
        params = self.editor.current_step_parameters
        selected = expand(names, params, 200) if names is not None else params
        upload_names = set(self.upload_names())
        return {
            "ok": True,
            "parameters": [
                self._info(params[name], include_docs, upload_names=upload_names)
                for name in selected
                if name in params
                and (not only_dirty or self.editor.is_current_parameter_dirty(params[name]))
                and (not only_different_from_fc or params[name].is_different_from_fc)
            ],
        }

    def amc_get_current_step(self, include_parameter_docs: bool = True, only_different_from_fc: bool = False) -> Result:
        """Explain the step and rules. Differences compare staged values against the cached FC values, which may be stale."""
        ed = self.editor
        step = ed.current_file
        definition = ed.get_configuration_step_definition()
        docs = {
            key: definition.get(key, "")
            for key in (
                "why",
                "why_now",
                "blog_text",
                "blog_url",
                "wiki_text",
                "wiki_url",
                "external_tool_text",
                "external_tool_url",
                "mandatory_text",
            )
        }
        for key in ("why", "why_now"):
            if docs[key] and _(docs[key]) != docs[key]:
                docs[key + "_en"] = docs[key]
                docs[key] = _(docs[key])
        docs["title"] = ed.get_documentation_frame_title()
        docs["mandatory_percent"] = ed.parse_mandatory_level_percentage(docs["mandatory_text"])[0]
        result = self.amc_get_step_parameters(
            only_different_from_fc=only_different_from_fc, include_docs=include_parameter_docs
        )
        result.update(
            step=step,
            presence_check_pending=self.presence_check_pending(),
            step_number=self._step_number(step),
            phase=ed.get_phase_for_step(step),
            documentation=docs,
            is_optional=ed.is_configuration_step_optional(step),
            component=ed.get_current_component(),
            plugin=ed.get_plugin(step),
            instructions_popup=ed.get_instructions_popup(step),
            has_unsaved_changes=ed.has_unsaved_changes(),
            rules={
                k: v for k, v in definition.items() if k not in docs and k not in {"plugin", "component", "instructions_popup"}
            },
        )
        if len(json.dumps(to_jsonable(result)).encode()) > 200000:
            for param in result["parameters"]:
                param.pop("documentation", None)
            result["truncated"] = True
        return result

    def cached_fc_parameters(
        self,
        names: list[str] | None = None,
        patterns: list[str] | None = None,
        current_step: bool = False,
        include_docs: bool = False,
    ) -> Result:
        """Read downloaded controller values for explicit names, patterns, or the current step."""
        ed = self.editor
        requested = expand((names or []) + (patterns or []), ed.fc_parameters, 200)
        if current_step:
            requested = bounded(dict.fromkeys([*requested, *ed.current_step_parameters]), 200)
        return {
            "ok": True,
            "parameters": {
                n: {
                    "value": ed.fc_parameters.get(n),
                    "text": self._value_text(n, ed.fc_parameters.get(n)),
                    "in_current_step": n in ed.current_step_parameters,
                    "default_value": ed.get_parameter_default(n),
                    **({"documentation": self._doc(n)} if include_docs else {}),
                }
                for n in requested
            },
            "missing": [n for n in requested if n not in ed.fc_parameters],
        }

    def _batch(self, expected_step: str, items: list, apply: Callable, limit: int = 50) -> Result:
        self.check_step(expected_step)
        items = bounded(items, limit)
        results = []
        outcome: Result = {"ok": True}
        try:
            for item in items:
                self.check_step(expected_step)
                name = item if isinstance(item, str) else item.name
                try:
                    results.append({"name": name, **apply(normalized(name), item)})
                except McpRequestError as exc:
                    # A confirmation can return after the request or editor has changed.
                    self.check_step(expected_step)
                    results.append({"name": name, "status": "error", **exc.result.data})
        except McpRequestError as exc:
            outcome = exc.result.data
        return {**outcome, "results": results, "has_unsaved_changes": self.editor.has_unsaved_changes()}

    def _row(self, name: str) -> ArduPilotParameter:
        if name not in self.editor.current_step_parameters:
            raise McpRequestError(McpErrorCode.PARAMETER_NOT_IN_STEP, "Add the parameter to the step first.")
        return self.editor.current_step_parameters[name]

    @staticmethod
    def _editable(p: ArduPilotParameter) -> None:
        if p.is_readonly:
            raise McpRequestError(McpErrorCode.PARAMETER_READONLY, "Parameter is read-only.")
        if not p.is_editable:
            raise McpRequestError(McpErrorCode.PARAMETER_NOT_EDITABLE, "Enable manual override first.")

    @staticmethod
    def _parse_value(p: ArduPilotParameter, value: str | float | list[int | str]) -> str:
        if isinstance(value, list):
            if not p.is_bitmask:
                raise McpRequestError(McpErrorCode.INVALID_VALUE, "A list of bits requires a bitmask parameter.")
            bits = set()
            for item in value:
                keys = [int(k) for k, label in p.bitmask_dict.items() if str(item).casefold() in {str(k), label.casefold()}]
                if len(keys) != 1:
                    raise McpRequestError(McpErrorCode.INVALID_VALUE, "Unknown or ambiguous bit.")
                bits.add(keys[0])
            return BitmaskHelper.get_value_from_keys(bits)
        # Numeric presets can also label shorthand codes (e.g. SERIAL7_BAUD 921 means 921600).
        numeric = str(value)
        try:
            float(numeric)
        except ValueError:
            matches = [str(k) for k, label in p.choices_dict.items() if label.casefold() == numeric.casefold()]
            if len(matches) != 1:
                raise McpRequestError(McpErrorCode.INVALID_VALUE, "Unknown or ambiguous choice. Use a numeric code.") from None
            numeric = matches[0]
        try:
            number = float(numeric)
            if not isfinite(number):
                raise ValueError
        except ValueError as exc:
            raise McpRequestError(McpErrorCode.INVALID_VALUE, "A finite number or documented choice is required.") from exc
        return str(int(number)) if p.is_bitmask and number.is_integer() else numeric

    def _apply_value_change(self, p: ArduPilotParameter, change: ValueChange) -> str:
        def confirm_range(message: str) -> None:
            self.confirm("out_of_range", f"{p.name} = {numeric}: {message}")
            if self.editor.current_step_parameters.get(p.name) is not p:
                raise McpRequestError(McpErrorCode.PARAMETER_NOT_IN_STEP, "The parameter changed during confirmation.")

        self._editable(p)
        numeric = self._parse_value(p, change.value)
        # The GUI choice widget only generates documented options. A client may supply any number.
        if p.is_multiple_choice:
            value = float(numeric)
            range_error = p.is_above_limit(value) or p.is_below_limit(value)
            if range_error:
                if not change.allow_out_of_range:
                    raise McpRequestError(McpErrorCode.OUT_OF_RANGE, range_error)
                confirm_range(range_error)
            elif all(value != float(choice) for choice in p.choices_dict):
                raise McpRequestError(McpErrorCode.INVALID_VALUE, "Select a documented choice for this parameter.")
        reason = " ".join(change.change_reason.splitlines()) if change.change_reason is not None else None
        update = self.editor.update_parameter_object(p, numeric, change_reason=reason)
        if update.status is ParameterValueUpdateStatus.CONFIRM_OUT_OF_RANGE:
            if not change.allow_out_of_range:
                raise McpRequestError(McpErrorCode.OUT_OF_RANGE, update.message or "Outside documented limits.")
            confirm_range(update.message or "Outside documented limits.")
            update = self.editor.update_parameter_object(p, numeric, include_range_check=False, change_reason=reason)
        if update.status is ParameterValueUpdateStatus.ERROR:
            raise McpRequestError(McpErrorCode.INVALID_VALUE, update.message or "Invalid value.")
        return str(update.status.value)

    def _set_value(self, name: str, change: ValueChange) -> Result:
        parameter = self._row(name)
        status = self._apply_value_change(parameter, change)
        return {"status": status, "parameter": self._info(parameter, docs=False)}

    def amc_set_parameter_values(self, expected_step: str, changes: list[ValueChange]) -> Result:
        """Edit staged values. Out-of-range edits may require confirmation in AMC."""
        return self._batch(expected_step, changes, self._set_value)

    def amc_set_change_reasons(self, expected_step: str, changes: list[ReasonChange]) -> Result:
        """Edit the single-line change reasons stored with step parameters."""

        def edit(name: str, change: ReasonChange) -> Result:
            p = self._row(name)
            self._editable(p)
            reason = " ".join(change.reason.splitlines())
            changed = reason != p.change_reason and self.editor.set_change_reason(name, reason)
            return {"status": "updated" if changed else "unchanged"}

        return self._batch(expected_step, changes, edit)

    def amc_add_parameters(
        self,
        expected_step: str,
        names: list[str],
        values: dict[str, str | float] | None = None,
        change_reasons: dict[str, str] | None = None,
    ) -> Result:
        """Add known parameters to the step, optionally with initial values and reasons."""
        values = {normalized(key): value for key, value in (values or {}).items()}
        change_reasons = {normalized(key): value for key, value in (change_reasons or {}).items()}

        def add(name: str, _item: str) -> Result:
            if name in self.editor.current_step_parameters:
                raise McpRequestError(McpErrorCode.PARAMETER_ALREADY_IN_STEP, "Parameter already exists in this step.")
            if len(change_reasons.get(name, "")) > 500:
                raise McpRequestError(McpErrorCode.INVALID_VALUE, "Change reasons are limited to 500 characters.")
            change = ValueChange(name=name, value=values.get(name, 0), change_reason=change_reasons.get(name))

            def prepare(parameter: ArduPilotParameter) -> None:
                if name in values:
                    if self._apply_value_change(parameter, change) == "updated" and change.change_reason is None:
                        parameter.set_change_reason("")
                elif change.change_reason is not None:
                    self._editable(parameter)
                    parameter.set_change_reason(" ".join(change.change_reason.splitlines()))

            try:
                added = self.editor.add_parameter_to_current_file(name, prepare=prepare)
            except (InvalidParameterNameError, OperationNotPossibleError) as exc:
                raise McpRequestError(McpErrorCode.PARAMETER_NOT_FOUND, "Could not add parameter.") from exc
            if not added:
                raise McpRequestError(McpErrorCode.PARAMETER_ALREADY_IN_STEP, "Parameter already exists in this step.")
            if name in values:
                return {"status": "updated", "parameter": self._info(self._row(name), docs=False)}
            return {"status": "updated"}

        return self._batch(expected_step, names, add, self.editor.MAX_BULK_ADD_SUGGESTIONS)

    def amc_delete_parameters(self, expected_step: str, names: list[str]) -> Result:
        """Remove parameters from the step. The user may be asked to confirm in AMC."""
        self.check_step(expected_step)
        parameters = ", ".join(normalized(n) for n in bounded(names, 50))
        self.confirm(
            "delete_parameter",
            _("Remove these parameters from step {step}?").format(step=expected_step) + f"\n\n{parameters}",
        )

        def delete(name: str, _item: str) -> Result:
            self._row(name)
            self.editor.delete_parameter_from_current_file(name)
            return {"status": "updated"}

        return self._batch(expected_step, names, delete)

    def amc_set_upload_flags(
        self,
        expected_step: str,
        flags: dict[str, bool] | None = None,
        select: Literal["all", "none", "different_from_fc"] | None = None,
    ) -> Result:
        """Choose parameters for the user's next upload in AMC."""
        self.check_step(expected_step)
        ed = self.editor
        if not ed.is_fc_connected:
            raise McpRequestError(McpErrorCode.FC_NOT_CONNECTED, "Download controller parameters first.")
        flags = {normalized(k): v for k, v in bounded((flags or {}).items(), 50)}
        if select:
            # Keep the next Upload header click in sync with the bulk choice.
            selected = {
                name
                for name, p in ed.current_step_parameters.items()
                if not p.is_readonly and (select == "all" or (select == "different_from_fc" and p.is_different_from_fc))
            }
            ed.upload_selection.set_all(ed.current_step_parameters, selected=bool(selected))
            for name in ed.current_step_parameters.keys() - selected:
                ed.upload_selection.set(name, selected=False)

        def edit(name: str, _item: str) -> Result:
            p = self._row(name)
            if p.is_readonly and flags[name]:
                raise McpRequestError(McpErrorCode.PARAMETER_READONLY, "Read-only parameter.")
            ed.upload_selection.set(name, selected=flags[name])
            return {"status": "updated"}

        result = self._batch(expected_step, list(flags), edit)
        result["flags"] = {n: ed.upload_selection.get(n, p, True) for n, p in ed.current_step_parameters.items()}
        if self.gui_complexity == "simple":
            result["warning"] = "Simple mode uploads every parameter."
        return result

    def amc_set_manual_override(self, expected_step: str, flags: dict[str, bool]) -> Result:
        """Enable or restore overrides for forced and derived parameters."""
        flags = {normalized(k): v for k, v in bounded(flags.items(), 50)}

        def edit(name: str, _item: str) -> Result:
            p = self._row(name)
            if p.is_readonly or not (p.is_forced or p.is_derived):
                raise McpRequestError(McpErrorCode.PARAMETER_NOT_EDITABLE, "Requires a writable forced or derived parameter.")
            changed = self.editor.set_manual_override(name, flags[name])
            return {"status": "updated" if changed else "unchanged", "parameter": self._info(p, docs=False)}

        return self._batch(expected_step, list(flags), edit)

    def _add_missing_parameter_suggestions(self, issues: list[dict[str, str]]) -> None:
        """Suggest documented enable or type parameters for missing controller parameters."""
        known = set(self.editor.documented_parameter_names())
        for issue in issues:
            if issue["code"] == "NOT_ON_FC":
                prefix = issue["parameter"].split("_")[0]
                enabling = next(
                    (name for name in (prefix + "_ENABLE", prefix + "_TYPE") if name in known and name != issue["parameter"]),
                    None,
                )
                if enabling:
                    issue["suggestion"] = f"Check {enabling} on the controller."

    def amc_validate_current_step(self, expected_step: str | None = None) -> Result:
        """Check values, upload choices and traceability for the current step."""
        if expected_step is not None:
            self.check_step(expected_step)
        return self.amc_validate_step(self.editor.current_file)

    def amc_validate_step(self, step: str) -> Result:
        """Validate any project step by filename without navigating. Use staged values for the active step."""
        if step not in self.editor.parameter_files():
            raise McpRequestError(McpErrorCode.STEP_NOT_FOUND, "The project has no such step.", step=step)
        params = {p.name: p for p in self._audit_parameters(step)}
        issues = self._step_issues(step, params)
        unknown = sum(
            not p.has_fc_value and not self.editor.is_parameter_confirmed_absent_from_fc(name) for name, p in params.items()
        )
        return {
            "ok": True,
            "step": step,
            "issues": issues,
            "summary": {
                "errors": sum(i["severity"] == "error" for i in issues),
                "warnings": sum(i["severity"] == "warning" for i in issues),
                "unknown_fc_value_count": unknown,
            },
        }

    def _step_issues(self, step: str, params: dict[str, ArduPilotParameter]) -> list[dict[str, str]]:
        ed = self.editor
        selected_names = set(self.upload_names()) if step == ed.current_file else params.keys()
        issues = [
            issue
            for n, p in params.items()
            for issue in parameter_issues(
                p,
                absent_from_fc=ed.is_parameter_confirmed_absent_from_fc(n),
                selected=n in selected_names,
                reboot=ed.parameter_requires_reboot(n),
                explicitly_added=step == ed.current_file and ed.is_parameter_explicitly_added(n),
            )
        ]
        issues.extend(derived_parameter_issues(params, ed.expected_derived_values(step)))
        self._add_missing_parameter_suggestions(issues)
        component = ed.get_step_component(step)
        components = ed.get_vehicle_components() if component else {}
        if component and component in components:
            snapshot = ed.component_edit_snapshot()
            fields = component_leaves({component: components[component]})
            _, errors = snapshot.validate_all_data(
                {path: str(value) for path, value in fields.items()}, check_port_conflicts=False
            )
            issues.extend({"severity": "error", "code": "COMPONENT_DATA_INVALID", "message": message} for message in errors)
        return issues

    def amc_get_vehicle_components(self, component: str | None = None) -> Result:
        """Read hardware configuration, usecase values and their field descriptions."""
        components = self.editor.get_vehicle_components()
        if component:
            if component not in components:
                raise McpRequestError(McpErrorCode.COMPONENT_PATH_NOT_FOUND, "Unknown component.")
            components = {component: components[component]}
        snapshot = self.editor.component_edit_snapshot()
        hints = {}
        for path, value in component_leaves(components).items():
            choices = snapshot.get_combobox_values_for_path(path)
            hints["/".join(path)] = {"type": type(value).__name__, **({"choices": choices} if choices else {})}
        return {
            "ok": True,
            "components": components,
            "usecase": self.editor.get_vehicle_usecase(),
            "usecase_fields": self.editor.get_vehicle_usecase_fields(),
            "current_step_component": self.editor.get_current_component(),
            "schema_hints": hints,
            "has_unsaved_changes": self.editor.has_unsaved_component_changes(),
        }

    def _audit_steps(self, from_step: int | None, to_step: int | None) -> Iterator[str]:
        if any(n is not None and not 0 <= n <= 99 for n in (from_step, to_step)) or (
            from_step is not None and to_step is not None and from_step > to_step
        ):
            raise McpRequestError(McpErrorCode.INVALID_VALUE, "Use an ascending step range between 0 and 99.")
        unbounded = from_step is None and to_step is None
        start, end = from_step or 0, to_step if to_step is not None else 99
        for step in self.editor.parameter_files():
            number = self._step_number(step)
            if unbounded or (number is not None and start <= number <= end):
                yield step

    def _audit_parameters(self, step: str) -> Iterator[ArduPilotParameter]:
        ed = self.editor
        if step == ed.current_file:
            yield from ed.current_step_parameters.values()
            return
        definition = ed.get_configuration_step_definition(step)
        for name, saved in ed.get_step_file_parameters(step).items():
            par = parameter_without_serial_metadata(name, saved)
            # Recognize persisted override markers without evaluating rules or replacing saved values.
            override = (par.comment or "").startswith(MANUAL_OVERRIDE_PREFIX)
            yield ArduPilotParameter(
                name,
                par,
                ed.get_parameter_metadata(name),
                fc_value=ed.fc_parameters.get(name),
                forced_par=par if override and name in definition.get("forced_parameters", {}) else None,
                derived_par=par if override and name in definition.get("derived_parameters", {}) else None,
            )

    @staticmethod
    def _page(rows: Iterable[Result], offset: int, limit: int) -> Result:
        if not 0 <= offset <= 2**31 - 1 or not MIN_LIMIT <= limit <= MAX_LIMIT:
            raise McpRequestError(
                McpErrorCode.LIMIT_EXCEEDED, f"Use a nonnegative offset and a limit between {MIN_LIMIT} and {MAX_LIMIT}."
            )
        page = list(islice(rows, offset, offset + limit + 1))
        return {
            "ok": True,
            "offset": offset,
            "next_offset": offset + limit if len(page) > limit else None,
            "parameters": page[:limit],
        }

    # These arguments are published individually in the MCP tool schema.
    def amc_get_steps(  # pylint: disable=too-many-arguments
        self,
        from_step: int | None = None,
        to_step: int | None = None,
        offset: int = 0,
        limit: PageLimit = 50,
        *,
        only_issues: bool = False,
        only_different_from_fc: bool = False,
    ) -> Result:
        """
        Audit inclusive step numbers, paged by parameter (empty steps count once). Compare to cached FC values.

        The active step uses staged edits; other steps use saved values. Filters apply before pagination.
        Unknown controller values are excluded from differences. Parameter counts cover the full step.
        """

        def rows() -> Iterator[Result]:
            for step in self._audit_steps(from_step, to_step):
                params = {p.name: p for p in self._audit_parameters(step)}
                issues = self._step_issues(step, params)
                issue_names = {issue.get("parameter") for issue in issues}
                matches = [
                    param
                    for param in params.values()
                    if (not only_issues or param.name in issue_names)
                    and (not only_different_from_fc or param.is_different_from_fc)
                ]
                include_step_row = not only_different_from_fc and (None in issue_names if only_issues else not params)
                row = {"step": step, "parameter_count": len(params), "issues": issues}
                for param in matches:
                    yield {**row, "param": param}
                if not matches and include_step_row:
                    yield {**row, "param": None}

        result = self._page(rows(), offset, limit)
        steps = []
        for step, step_rows in groupby(result.pop("parameters"), key=lambda row: row["step"]):
            page = list(step_rows)
            parameters = [self._audit_fields(row["param"]) for row in page if row["param"] is not None]
            names = {param["name"] for param in parameters}
            steps.append(
                {
                    "step": step,
                    "step_number": self._step_number(step),
                    "current": step == self.editor.current_file,
                    "parameter_count": page[0]["parameter_count"],
                    "parameters": parameters,
                    "issues": [i for i in page[0]["issues"] if "parameter" not in i or i["parameter"] in names],
                }
            )
        return {**result, "steps": steps}

    def amc_get_step_diffs(
        self,
        from_step: int | None = None,
        to_step: int | None = None,
        missing_reason_only: bool = False,
        offset: int = 0,
        limit: PageLimit = 50,
    ) -> Result:
        """
        List only changes from cached FC values (possibly stale), with reasons, across inclusive step numbers.

        Uses staged values for the active step and saved values elsewhere. Unknown FC values are excluded.
        Set missing_reason_only to find undocumented changes. Continue with next_offset until null.
        """
        if not self.editor.fc_parameters:
            raise McpRequestError(McpErrorCode.FC_NOT_CONNECTED, "Download controller parameters before comparing steps.")
        rows = (
            {"step": step, **self._audit_fields(param)}
            for step in self._audit_steps(from_step, to_step)
            for param in self._audit_parameters(step)
            if param.is_different_from_fc and (not missing_reason_only or not param.change_reason.strip())
        )
        return self._page(rows, offset, limit)

    def _selected_names(self) -> Iterable[str]:
        ed = self.editor
        if self.gui_complexity == "simple":
            return ed.current_step_parameters
        return ed.upload_selection.selected_names(ed.current_step_parameters, ed.is_fc_connected)

    def amc_get_upload_preview(self, offset: int = 0, limit: PageLimit = 50) -> Result:
        """Preview selected changes against cached FC values without writing. Null differences lack a known FC value."""
        ed = self.editor
        if not ed.fc_parameters:
            raise McpRequestError(McpErrorCode.FC_NOT_CONNECTED, "Download controller parameters before previewing.")
        rows = (
            {
                **self._audit_fields(param),
                "readonly": param.is_readonly,
                "reboot_required": ed.parameter_requires_reboot(param.name),
            }
            for param in (ed.current_step_parameters[name] for name in self.upload_names())
            if param.is_different_from_fc or not param.has_fc_value
        )
        return {"step": ed.current_file, **self._page(rows, offset, limit)}

    def amc_get_project_overview(self) -> Result:
        """List steps and phases, project progress and differences from the downloaded controller."""
        ed = self.editor
        files = ed.parameter_files()
        phases = ed.get_sorted_phases_with_end_and_weight(ed.get_last_configuration_step_number() or 0)
        current = files.index(ed.current_file) if ed.current_file in files else -1
        steps = []
        for index, step in enumerate(files):
            params = list(self._audit_parameters(step))
            different = [p.name for p in params if p.is_different_from_fc]
            absent = sum(ed.is_parameter_confirmed_absent_from_fc(p.name) for p in params)
            definition = ed.get_configuration_step_definition(step)
            mandatory = definition.get("mandatory_text", "")
            steps.append(
                {
                    "step": step,
                    "step_number": self._step_number(step),
                    "phase": ed.get_phase_for_step(step),
                    "mandatory_text": mandatory,
                    "mandatory_percent": ed.parse_mandatory_level_percentage(mandatory)[0],
                    "is_optional": ed.is_configuration_step_optional(step),
                    "component": definition.get("component"),
                    "plugin": ed.get_plugin(step),
                    "parameter_count": len(params),
                    "different_from_fc_count": len(different) if ed.is_fc_connected else None,
                    "missing_on_fc_count": absent if ed.is_fc_connected else None,
                    "unknown_fc_value_count": (
                        sum(not p.has_fc_value for p in params) - absent if ed.is_fc_connected else None
                    ),
                    "different_from_fc": different[:20],
                    "status": "current" if index == current else "before_current" if index < current else "after_current",
                }
            )
        missing = ed.missing_project_parameter_names()
        return {
            "ok": True,
            **ed.project_identity(),
            "current_step": ed.current_file,
            "last_uploaded_step": ed.get_last_uploaded_step(),
            "steps": steps,
            "phases": [{"name": k, **v} for k, v in phases.items()],
            "has_unsaved_changes": ed.has_unsaved_changes() or ed.has_unsaved_component_changes(),
            "fc_params_missing_or_different_in_project": missing[:200],
            "truncated": len(missing) > 200,
        }

    def amc_get_parameter_provenance(self, names: list[str]) -> Result:
        """Trace parameters across saved step files, unsaved edits and the tuning report."""
        ed = self.editor
        candidates = set(ed.documented_parameter_names()) | ed.current_step_parameters.keys()
        for step in ed.parameter_files():
            candidates.update(ed.get_step_file_parameters(step))
        history = None
        notes = []
        try:
            history = load_tuning_report(str(Path(ed.get_vehicle_directory()) / "tuning_report.csv"))
        except FileNotFoundError:
            pass
        except ValueError as exc:
            notes.append(str(exc))
        params = []
        for name in expand(names, candidates, 50):
            row = ed.get_parameter_provenance(name)
            row["tuning_history"] = (
                {"steps": history.steps, "values": history.values[name]} if history and name in history.values else None
            )
            params.append(row)
        return {"ok": True, "parameters": params, "notes": notes}

    def amc_set_vehicle_component_values(
        self, expected_step: str, changes: list[ComponentChange], save: bool = False
    ) -> Result:
        """Update hardware fields after validation and confirmation in AMC. Components drive derived parameters."""
        self.check_step(expected_step)
        try:
            proposal = self.editor.component_edit_snapshot().prepare_component_edits(
                (tuple(change.path), change.value) for change in bounded(changes, 30)
            )
        except ComponentEditError as exc:
            raise _component_edit_error(exc) from exc
        changed = [asdict(change) for change in proposal.changes]
        question = (
            _("Apply these changes in step {step} and save all pending component edits to vehicle_components.json now?")
            if save
            else _("Apply these component changes in step {step} without saving them to disk?")
        )
        lines = [
            f"{' / '.join(item['path'])}\n"
            f"{json.dumps(item['old'], ensure_ascii=False)} → {json.dumps(item['new'], ensure_ascii=False)}"
            for item in changed
        ]
        self.confirm("component_edit", "\n\n".join([question.format(step=expected_step), *lines]))
        self.check_step(expected_step)
        before = {n: p.get_new_value() for n, p in self.editor.current_step_parameters.items() if p.is_derived}
        if self.apply_components(proposal.components) is None:
            raise McpRequestError(McpErrorCode.USER_DECLINED, "The connection change was cancelled in AMC.")
        result = {
            "ok": True,
            "changes": changed,
            "derived_parameters": {
                n: p.get_new_value()
                for n, p in self.editor.current_step_parameters.items()
                if p.is_derived and before.get(n) != p.get_new_value()
            },
        }
        if save:
            error_occurred, message = self.editor.save_vehicle_components()
            result.update(ok=not error_occurred, message=message)
        result["has_unsaved_changes"] = self.editor.has_unsaved_component_changes()
        return result

    def amc_set_vehicle_usecase(self, expected_step: str, changes: list[UsecaseChange], save: bool = False) -> Result:
        """Update mission and operating context fields after confirmation in AMC; optionally save to disk."""
        self.check_step(expected_step)
        items = bounded(changes, 7)
        names = [change.name for change in items]
        if not items or len(names) != len(set(names)):
            raise McpRequestError(McpErrorCode.INVALID_VALUE, "Provide unique usecase field names.")
        fields = self.editor.get_vehicle_usecase_fields()
        unknown = [name for name in names if name not in fields]
        if unknown:
            raise McpRequestError(McpErrorCode.INVALID_VALUE, "Unknown usecase field.", fields=unknown)
        before = self.editor.get_vehicle_usecase()
        proposed = {change.name: change.value for change in items}
        changed = [
            {"name": name, "old": before.get(name, ""), "new": value}
            for name, value in proposed.items()
            if before.get(name, "") != value
        ]
        if changed or save:
            lines = [
                f"{item['name']}\n{json.dumps(item['old'], ensure_ascii=False)} → "
                f"{json.dumps(item['new'], ensure_ascii=False)}"
                for item in changed
            ]
            question = (
                _("Apply these usecase changes and save all pending vehicle component and usecase edits now?")
                if save
                else _("Apply these usecase changes in memory without saving them to disk?")
            )
            self.confirm("component_edit", "\n\n".join([question, *lines]))
            self.check_step(expected_step)
            if changed:
                updated = self.editor.set_vehicle_usecase(proposed)
                if set(updated) != set(proposed):
                    raise McpRequestError(McpErrorCode.INVALID_VALUE, "The vehicle usecase could not be updated.")
        if save:
            error_occurred, message = self.editor.save_vehicle_components()
            if error_occurred:
                return {"ok": False, "changes": changed, "message": message}
        return {
            "ok": True,
            "changes": changed,
            "usecase": self.editor.get_vehicle_usecase(),
            "saved": save,
            "has_unsaved_changes": self.editor.has_unsaved_component_changes(),
        }
