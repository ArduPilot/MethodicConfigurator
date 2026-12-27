"""
Schema-aware numeric samples and event intervals for GNSS log analysis.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-License-Identifier: GPL-3.0-or-later
"""

from collections.abc import Iterator

import numpy as np

from ardupilot_methodic_configurator.log_analysis.data_model_log_samples import SensorSeries, continuous_slices

# Fields describe capabilities, not firmware-version assumptions. UBX1 is the
# actual DataFlash message name (there is no generic UBX.jamInd message).
RECEIVER_FIELDS = {"AERG": ("Jam", "Spf"), "ILB5": ("GJS", "GSS"), "UBX1": ("jamInd",)}


def receiver_gap_limit(times: np.ndarray) -> float:
    """Allow normal slow receiver diagnostics while bounding gaps to fifteen seconds."""
    differences = np.diff(times)
    regular = differences[np.isfinite(differences) & (differences > 0)]
    return max(2.0, min(15.0, 3 * float(np.median(regular)))) if len(regular) else 2.0


def event_intervals(times: np.ndarray, levels: np.ndarray, max_gap_s: float = 2.0) -> Iterator[tuple[int, int, int]]:
    """Group equal positive levels, preserving warning/critical changes and unknown gaps."""
    for section in continuous_slices(times, np.isfinite(levels) & (levels > 0), max_gap_s):
        start = section.start
        for index in range(section.start + 1, section.stop):
            if levels[index] != levels[start]:
                yield start, index - 1, int(levels[start])
                start = index
        yield start, section.stop - 1, int(levels[start])


def aligned_values(series: SensorSeries, times: np.ndarray, field: str, max_age_s: float) -> np.ndarray:
    """Match the last recorded state with a bounded age; never extrapolate through gaps."""
    result = np.full(times.shape, np.nan)
    if np.any(np.diff(series.times) < 0):
        return result  # Repeated boot-time epochs cannot be aligned unambiguously.
    values = series.fields[field]
    for section in continuous_slices(series.times, np.isfinite(values), max_age_s):
        sample_times = series.times[section]
        indices = np.searchsorted(sample_times, times, side="right") - 1
        safe_indices = np.maximum(indices, 0)
        valid = (indices >= 0) & (times - sample_times[safe_indices] <= max_age_s)
        result[valid] = values[section][safe_indices[valid]]
    return result
