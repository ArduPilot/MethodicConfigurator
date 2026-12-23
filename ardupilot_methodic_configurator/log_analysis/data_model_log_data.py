"""
In-memory ArduPilot log data structures.

These classes contain no file or pymavlink access. Backend parsers populate
them, and data-model analysis code consumes them.

SPDX-FileCopyrightText: 2024-2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any

import numpy as np

from ardupilot_methodic_configurator import _
from ardupilot_methodic_configurator.log_analysis.data_model_parameter_history import (
    MissingTimestampScalingError,
    ParameterHistory,
)


@dataclass
class MessageSchema:  # pylint: disable=too-many-instance-attributes
    """Message type's FMT schema and units for its stored and scaled values."""

    name: str
    msg_type: int
    length: int

    format: str
    fields: list[str]
    stored_units: list[str]
    scaled_units: list[str]
    multipliers: list[float | None]
    multipliers_applied_at_ingest: list[bool]

    records: int = 0
    unverified_scaling_fields: tuple[str, ...] = ()

    def has_verified_scaling(self, field_name: str) -> bool:
        """Return whether ``field_name`` can safely be exposed in canonical units."""
        if field_name in self.unverified_scaling_fields:
            return False

        try:
            field_index = self.fields.index(field_name)
        except ValueError:
            return True

        if field_index < len(self.multipliers_applied_at_ingest) and self.multipliers_applied_at_ingest[field_index]:
            return True

        if field_index < len(self.multipliers) and self.multipliers[field_index] is not None:
            return True

        return (
            field_index < len(self.scaled_units)
            and field_index < len(self.stored_units)
            and bool(self.scaled_units[field_index])
            and self.scaled_units[field_index] == self.stored_units[field_index]
        )


@dataclass
class LogData:  # pylint: disable=too-many-instance-attributes
    """
    Store parsed log metadata and one structured numpy array per message type.

    Attributes:
        schemas: Message definitions extracted from FMT/FMTU/UNIT/MULT, keyed
            by message name. ``stored_units`` describes decoded values in
            ``_raw_messages`` and returned with ``scaled=False``;
            ``scaled_units`` describes values returned with ``scaled=True``.
            ``multipliers_applied_at_ingest`` records fields whose multiplier
            has already been applied without widening the stored dtype.
        _raw_messages: Per message type, a structured numpy array containing
            decoded values for that message type, except ``PARM``. Parameter
            records are retained compactly in ``parameter_history`` instead of
            materialized as a NumPy array. Array access is provided through
            get_message_columns(), get_field() or iter_message_records().
        msg_count: Total number of decoded messages for each message type name.
        parameter_defaults: Default values reported by PARM records, separate
            from the timestamped parameter history.

        ``PARM`` remains present in ``schemas`` and ``msg_count`` but has no
        entry in ``_raw_messages`` when populated by the binary-log extractor.

    """

    schemas: dict[str, MessageSchema] = field(default_factory=dict)
    _raw_messages: dict[str, np.ndarray] = field(default_factory=dict, repr=False)
    msg_count: dict[str, int] = field(default_factory=dict)

    flight_duration_sec: float | None = None
    log_file_size: int = 0
    vehicle_type: str | None = None
    firmware_version: tuple[int, int, int] | None = None
    # Populated during the extractor's first pass. ``None`` permits lightweight
    # in-memory LogData instances used by alternate backends and tests.
    parameter_history: ParameterHistory | None = None
    parameter_defaults: dict[str, float] = field(default_factory=dict)

    def get_message_columns(self, message_name: str) -> np.ndarray | None:
        """Return the structured numpy array for one message type, if present."""
        return self._raw_messages.get(message_name)

    def add_message_columns(self, message_name: str, columns: np.ndarray, schema: MessageSchema | None = None) -> None:
        """Add in-memory columns for tests or alternate backends without touching private storage."""
        self._raw_messages[message_name] = columns
        self.msg_count[message_name] = int(columns.size)
        if schema is not None:
            self.schemas[message_name] = schema

    def get_field(self, message_name: str, field_name: str, scaled: bool = True) -> np.ndarray:
        """
        Return one field as an array.

        If scaled is True, apply the schema multiplier for that field before
        returning the data. Fixed-width byte strings are decoded to text.
        """
        array = self._raw_messages[message_name]
        field_info = array.dtype.fields
        if field_info is None:
            error_message = _("Structured array for {message_type} is missing field metadata").format(
                message_type=message_name
            )
            raise ValueError(error_message)

        values = array[field_name]
        if values.dtype.kind == "S":
            return np.char.decode(values, "ascii", errors="ignore")

        if not scaled:
            return values

        self._require_verified_timestamp_scaling(message_name, field_name)
        multiplier = self._field_multiplier(message_name, field_name)
        return scale_field_values(values, multiplier)

    def has_verified_timestamp_scaling(self, message_name: str, field_name: str = "TimeUS") -> bool:
        """Return whether scaled access to ``message_name.field_name`` is backed by verified scaling."""
        schema = self.schemas.get(message_name)
        if schema is None:
            return True
        return schema.has_verified_scaling(field_name)

    def unverified_timestamp_messages(self, field_name: str = "TimeUS") -> tuple[str, ...]:
        """Return populated message names whose ``field_name`` lacks verified scaling metadata."""
        return tuple(
            sorted(
                message_name
                for message_name, array in self._raw_messages.items()
                if array.size > 0
                and field_name in (array.dtype.names or ())
                and not self.has_verified_timestamp_scaling(message_name, field_name)
            )
        )

    def _require_verified_timestamp_scaling(self, message_name: str, field_name: str) -> None:
        if field_name == "TimeUS" and not self.has_verified_timestamp_scaling(message_name, field_name):
            error_message = _("Missing FMTU timestamp-scaling metadata for {message_type}.{field_name}").format(
                message_type=message_name, field_name=field_name
            )
            raise MissingTimestampScalingError(error_message)

    def iter_message_records(self, message_name: str, scaled: bool = True) -> Iterator[dict[str, Any]]:
        """
        Yield decoded records for one message type.

        When scaled is True, apply schema multipliers before returning each
        record. String fields are decoded to text and fixed-size array fields are
        converted to lists.
        """
        array = self._raw_messages.get(message_name)
        if array is None:
            return

        schema = self.schemas.get(message_name)
        if schema is None:
            return

        if scaled and "TimeUS" in schema.fields:
            self._require_verified_timestamp_scaling(message_name, "TimeUS")

        for row in array:
            record: dict[str, Any] = {}
            for field_name in schema.fields:
                value = row[field_name]
                if isinstance(value, np.ndarray):
                    value = value.tolist()
                elif isinstance(value, np.generic):
                    value = value.item()

                if isinstance(value, bytes):
                    value = value.decode("ascii", "ignore")

                if scaled:
                    self._require_verified_timestamp_scaling(message_name, field_name)
                    multiplier = self._field_multiplier(message_name, field_name)
                    if multiplier is not None and multiplier != 1 and not isinstance(value, str):
                        if isinstance(value, list):
                            value = scale_field_values(np.asarray(value), multiplier).tolist()
                        else:
                            value = scale_field_values(np.asarray(value), multiplier)[()]

                record[field_name] = value
            yield record

    def _field_multiplier(self, message_name: str, field_name: str) -> float | None:
        schema = self.schemas.get(message_name)
        if schema is None:
            return None

        try:
            field_index = schema.fields.index(field_name)
        except ValueError:
            return None

        if field_index >= len(schema.multipliers) or field_index >= len(schema.multipliers_applied_at_ingest):
            return None

        if schema.multipliers_applied_at_ingest[field_index]:
            return None

        return schema.multipliers[field_index]


def has_verified_timestamp_scaling(log_data: object, message_name: str, field_name: str = "TimeUS") -> bool:
    """Return whether scaled timestamp access is verified, tolerating minimal test doubles."""
    checker = getattr(log_data, "has_verified_timestamp_scaling", None)
    if callable(checker):
        return bool(checker(message_name, field_name))
    return True


def scale_field_values(values: np.ndarray, multiplier: float | None) -> np.ndarray:
    """Apply one deferred fixed-point or FMTU multiplier to stored values."""
    if multiplier is None or multiplier == 1:
        return values

    return values * multiplier
