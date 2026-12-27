"""
Preserve staged parameter edits when the current configuration step is rebuilt.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

from collections.abc import Callable, Collection, Iterable, Mapping
from contextlib import suppress
from dataclasses import dataclass

from ardupilot_methodic_configurator.data_model_ardupilot_parameter import ArduPilotParameter, ParameterUnchangedError
from ardupilot_methodic_configurator.data_model_par_dict import Par


@dataclass(frozen=True)
class _ParameterEdit:
    """Value, reason and override independent of the lifetime of a displayed row."""

    value: str | None
    reason: str
    manual_override: bool

    @classmethod
    def capture(cls, row: ArduPilotParameter) -> "_ParameterEdit":
        value = None
        if row.is_editable:
            # Bitmasks must be restored as integer text.
            value = row.value_as_string if row.is_bitmask else str(row.get_new_value())
        return cls(value, row.change_reason, row.manual_override_for_file)

    def apply_to(self, row: ArduPilotParameter) -> None:
        row.restore_manual_override(self.manual_override)
        if self.value is not None and row.is_editable:
            with suppress(ParameterUnchangedError):
                row.set_new_value(self.value, ignore_out_of_range=True)
            row.set_change_reason(self.reason)


class StagedParameterEdits:
    """Retain one step's membership changes and edits hidden by step rules."""

    def __init__(self) -> None:
        self._membership: dict[str, ArduPilotParameter | None] = {}
        self._deferred: dict[str, _ParameterEdit] = {}

    def reset(self) -> None:
        """Forget staged edits after saving or loading a step."""
        self._membership.clear()
        self._deferred.clear()

    def changed_membership(self) -> Iterable[str]:
        """Return names with a staged addition or deletion."""
        return self._membership.keys()

    def is_added(self, name: str) -> bool:
        """Return whether the user added or re-added the row."""
        return self._membership.get(name) is not None

    def added_names(self) -> Iterable[str]:
        """Return staged row names that reserve rename destinations."""
        return (name for name, row in self._membership.items() if row is not None)

    def deleted_names(self) -> Iterable[str]:
        """Return names the user removed."""
        return (name for name, row in self._membership.items() if row is None)

    def is_deleted(self, name: str) -> bool:
        """Return whether the user explicitly removed the row."""
        return name in self._membership and self._membership[name] is None

    def replace_membership(self, name: str, row: ArduPilotParameter | None, saved_name: str) -> None:
        """Record an add or delete and discard any superseded edit."""
        self._membership[name] = row
        self._deferred.pop(saved_name, None)

    def rename_deletion(self, old: str, new: str) -> None:
        """Keep a deleted row hidden when its displayed name changes."""
        if self.is_deleted(old) and not self.is_added(new):
            del self._membership[old]
            self._membership[new] = None

    def forget_membership(self, name: str) -> None:
        """Release a row when another explicit operation supersedes its addition."""
        del self._membership[name]

    def set_manual_override(self, row: ArduPilotParameter, enabled: bool, saved_name: str) -> bool:
        """Toggle an override, invalidating a hidden edit only when the flag changes."""
        changed = row.is_manual_override != enabled
        row.set_manual_override(enabled)
        if changed:
            self._deferred.pop(saved_name, None)
            staged = self._membership.get(row.name)
            if staged is not None and (staged.is_forced or staged.is_derived):
                # Re-enabling a saved override can leave the row clean. Keep that choice on an explicitly added row.
                self._membership[row.name] = row
        return changed

    def defer_absent(self, saved_name: str, row: ArduPilotParameter) -> None:
        """Keep edits when a presence check hides a previously displayed row."""
        # A disabled manual override is dirty even though the rule now locks the row.
        if row.is_dirty and saved_name not in self._deferred:
            self._deferred[saved_name] = _ParameterEdit.capture(row)

    def snapshot(
        self,
        rows: Mapping[str, ArduPilotParameter],
        *,
        renames: Mapping[str, str],
        autoimported: set[str],
        retained_protocols: Collection[str],
    ) -> dict[str, _ParameterEdit]:
        """Capture edits under their file names before the rows are replaced."""
        saved_names = {new: old for old, new in renames.items()}
        for name in autoimported & rows.keys():
            row = rows[name]
            if row.is_editable and row.is_dirty:
                # Once edited, keep the auto-import even if the FC value returns to its default.
                self._membership.setdefault(name, row)
        edits = self._deferred.copy()
        for name, row in rows.items():
            saved_name = saved_names.get(name, name)
            can_replace_deferred = row.is_editable or saved_name not in self._deferred
            if (
                (row.manual_override_for_file or (row.is_dirty and not self.is_added(name)))
                and name not in retained_protocols
                and can_replace_deferred
            ):
                edits[saved_name] = _ParameterEdit.capture(row)
        return edits

    def restore_added_rows(
        self,
        rows: dict[str, ArduPilotParameter],
        fc_values: Mapping[str, float],
        create_row: Callable[[str, Par], ArduPilotParameter],
    ) -> None:
        """Reapply additions while letting the current rules determine editability."""
        for name, staged in self._membership.items():
            if staged is None:
                continue
            rebuilt = rows.get(name)
            staged_rule = staged.is_forced or staged.is_derived
            if rebuilt is not None and (rebuilt.is_forced or rebuilt.is_derived or staged_rule):
                _ParameterEdit.capture(staged).apply_to(rebuilt)
                if staged.is_manual_override or not (rebuilt.is_forced or rebuilt.is_derived):
                    self._membership[name] = rebuilt
                continue

            row = staged
            if staged_rule:
                row = create_row(name, Par(staged.value_on_file, ""))
                self._membership[name] = row
            row.set_fc_value(fc_values.get(name))
            rows[name] = row
            if staged_rule:
                _ParameterEdit.capture(staged).apply_to(row)

    def restore_values(
        self,
        rows: Mapping[str, ArduPilotParameter],
        edits: Mapping[str, _ParameterEdit],
        *,
        renames: Mapping[str, str],
        retained_protocols: Collection[str],
    ) -> None:
        """Apply edits to rebuilt rows or defer them while a rule prevents editing."""
        self._deferred.clear()
        restorable: dict[str, _ParameterEdit] = {}
        for saved_name, edit in edits.items():
            name = renames.get(saved_name, saved_name)
            if name in retained_protocols:
                continue
            row = rows.get(name)
            if row is None or (edit.value is not None and not row.is_editable and not edit.manual_override):
                self._deferred[saved_name] = edit
            else:
                restorable[name] = edit
        for name, edit in restorable.items():
            edit.apply_to(rows[name])
