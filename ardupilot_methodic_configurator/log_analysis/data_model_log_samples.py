"""
Shared helpers that split logged data into per-sensor numeric time series.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later

"""

from collections.abc import Iterator
from dataclasses import dataclass

import numpy as np

from ardupilot_methodic_configurator.log_analysis.data_model_log_data import LogData


def numeric_fields(log_data: LogData, message: str, fields: tuple[str, ...]) -> dict[str, np.ndarray] | None:
    """Read canonical scaled values without assuming fields exist in this firmware."""
    columns = log_data.get_message_columns(message)
    if columns is None or not columns.size or not set(fields).issubset(columns.dtype.names or ()):
        return None
    if any(columns.dtype[field].kind not in "biuf" for field in fields):
        return None
    return {field: np.asarray(log_data.get_field(message, field), dtype=np.float64) for field in fields}


def continuous_slices(times: np.ndarray, valid: np.ndarray, max_gap_s: float) -> Iterator[slice]:
    """Yield finite, strictly increasing stretches without bridging bad records or gaps."""
    valid = valid & np.isfinite(times) & (times >= 0)
    start: int | None = None
    for index, timestamp in enumerate(times):
        connected = index > 0 and 0 < timestamp - times[index - 1] <= max_gap_s
        if start is not None and (not valid[index] or not connected):
            yield slice(start, index)
            start = None
        if valid[index] and start is None:
            start = index
    if start is not None:
        yield slice(start, len(times))


@dataclass(frozen=True)
class SensorSeries:
    """One sensor's ordered records; invalid rows remain to break continuity."""

    instance: int | None
    fields: dict[str, np.ndarray]

    @property
    def times(self) -> np.ndarray:
        """Canonical seconds since boot."""
        return self.fields["TimeUS"]


def sensor_series(log_data: LogData, message: str, fields: tuple[str, ...]) -> list[SensorSeries]:
    """Split instance-tagged data; never silently combine two receivers or IMUs."""
    values = numeric_fields(log_data, message, tuple(dict.fromkeys(("TimeUS", *fields))))
    if values is None:
        return []
    columns = log_data.get_message_columns(message)
    names = columns.dtype.names if columns is not None else ()
    instance_field = next((name for name in ("I", "Instance", "C", "IMU") if name in (names or ())), None)
    if instance_field is None:
        return [SensorSeries(None, values)]
    identity = numeric_fields(log_data, message, (instance_field,))
    if identity is None:
        return []
    instances = identity[instance_field]
    valid_ids = np.isfinite(instances) & (instances >= 0) & (instances <= 255) & (instances == np.floor(instances))
    return [
        SensorSeries(int(instance), {name: data[instances == instance] for name, data in values.items()})
        for instance in np.unique(instances[valid_ids])
    ]
