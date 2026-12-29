"""
Independent recorded evidence for Plane RC failsafe analysis.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2026 Donald Smith

SPDX-License-Identifier: GPL-3.0-or-later
"""

import math
import re
from dataclasses import dataclass, replace
from enum import StrEnum

from ardupilot_methodic_configurator.log_analysis.data_model_log_data import LogData
from ardupilot_methodic_configurator.log_analysis.data_model_parameter_history import ParameterHistory


class EvidenceState(StrEnum):
    """Presence and interpretability, independent of clock quality."""

    ABSENT = "absent"
    EMPTY = "empty"
    UNINTERPRETABLE = "uninterpretable"
    PARTIAL = "partial"
    USABLE = "usable"


@dataclass(frozen=True)
class Observation:  # pylint: disable=too-many-instance-attributes
    """One source observation/run, never a test verdict or inferred action."""

    source: str
    ordinal: int
    last_ordinal: int
    kind: str
    time_s: float | None
    raw_time: float | None
    value: int | None = None
    reason: int | None = None
    text: str = ""
    target: str | None = None
    raw_value: str = ""


@dataclass(frozen=True)
class StreamEvidence:  # pylint: disable=too-many-instance-attributes
    """Actual row coverage and chronological qualification for one source."""

    source: str
    state: EvidenceState
    rows: int
    interpretable_rows: int
    chronological: bool
    observations: tuple[Observation, ...] = ()
    schema_present: bool = False
    required_fields_present: bool = False


@dataclass(frozen=True)
class InputInterval:
    """Sampled assertion to valid input; elapsed time is not an RF outage duration."""

    start: Observation
    recovery: Observation | None
    uncertain_states: tuple[Observation, ...] = ()
    barrier: bool = False

    @property
    def elapsed_s(self) -> float | None:
        """Return endpoint elapsed time only; unknown states qualify continuity."""
        if self.recovery is None or self.start.time_s is None or self.recovery.time_s is None:
            return None
        return self.recovery.time_s - self.start.time_s

    @property
    def continuity_uncertain(self) -> bool:
        """Even known endpoint times cannot certify intervening unknown states."""
        return bool(self.uncertain_states) or self.barrier


@dataclass(frozen=True)
class StageSequence:
    """MSG-only entry/progression/clear observations; no invented clears."""

    onset: Observation
    clear: Observation | None = None
    promoted_by: Observation | None = None
    ambiguous: bool = False


@dataclass(frozen=True)
class Configuration:
    """Logged setting at an observation time, with explicit lookup uncertainty."""

    observation: Observation
    name: str
    value: float | None
    ambiguous: bool = False
    time_qualified: bool = True
    raw_value: str | None = None


@dataclass(frozen=True)
class Association:
    """Unique interior membership and optional actual-mode handler corroboration."""

    observation: Observation
    interval: int
    mode: Observation | None = None
    configuration_stable: bool = False


@dataclass(frozen=True)
class PlaneRCFailsafeEvidence:  # pylint: disable=too-many-instance-attributes
    """RC-local immutable facts; no report, recommendations or success Boolean."""

    supported: bool
    version: tuple[int, int, int | None] | None
    qualifications: tuple[str, ...]
    diagnostics: tuple[str, ...]
    streams: tuple[StreamEvidence, ...] = ()
    intervals: tuple[InputInterval, ...] = ()
    stages: tuple[StageSequence, ...] = ()
    configuration: tuple[Configuration, ...] = ()
    associations: tuple[Association, ...] = ()


_VEHICLES = r"ArduPlane|ArduCopter|ArduRover|ArduSub|AntennaTracker|Blimp"
_BANNER = re.compile(rf"^({_VEHICLES}) V(\d+)\.(\d+)(?:\.(\d+))?(?=$|[- (])")
_STABLE = re.compile(rf"(?:{_VEHICLES}) V\d+\.\d+(?:\.\d+)?(?: \([0-9a-fA-F]+\))?")
_FIELDS = {"RCI2": ("Flags",), "MSG": ("Message",), "MODE": ("ModeNum", "Rsn"), "ARM": ("ArmState",)}
_SETTINGS = ("FS_SHORT_ACTN", "FS_LONG_ACTN", "THR_FAILSAFE", "RC_FS_TIMEOUT", "FS_LONG_TIMEOUT", "Q_ENABLE")
_LITERALS = {
    "Throttle failsafe on": "latch_on",
    "Throttle failsafe off": "latch_off",
    "RC Short Failsafe On": "short_on",
    "RC Short Failsafe Cleared": "short_clear",
    "RC Long Failsafe Cleared": "long_clear",
}
_PREFIXES = {"RC Short Failsafe: switched to ": "short_on", "RC Long Failsafe On: switched to ": "long_on"}


def _number(value: object) -> float | None:
    try:
        result = float(str(value))
    except (ValueError, TypeError, OverflowError):
        return None
    return result if math.isfinite(result) else None


def _integer(value: object) -> int | None:
    result = _number(value)
    return int(result) if result is not None and result.is_integer() and 0 <= result <= 255 else None


def _columns(log: LogData, source: str) -> tuple[str, ...]:
    data = log.get_message_columns(source)
    return (data.dtype.names or ()) if data is not None else ()


def _clock(log: LogData, source: str) -> bool:
    schema = log.schemas.get(source)
    if schema is None or "TimeUS" not in schema.fields:
        return False
    i = schema.fields.index("TimeUS")
    if any(i >= len(values) for values in (schema.multipliers, schema.scaled_units, schema.multipliers_applied_at_ingest)):
        return False
    scale = schema.multipliers[i]
    return scale is not None and math.isfinite(scale) and scale > 0 and schema.scaled_units[i] == "s"


def _identity(log: LogData) -> tuple[bool, tuple[int, int, int | None] | None, list[str], list[str]]:
    # Keep bounded identity reconciliation local, rather than a shared firmware parser.
    # pylint: disable=too-many-locals,too-many-branches
    identities: list[tuple[str, int, int, int | None]] = []
    qualifications: list[str] = []
    for source, field in (("VER", "FWS"), ("MSG", "Message")):
        if field not in _columns(log, source):
            continue
        for text in log.get_field(source, field):
            label = str(text).strip()
            for part in label.removesuffix("]").split(" ["):
                matched = _BANNER.match(part)
                if matched:
                    identities.append((matched[1], int(matched[2]), int(matched[3]), int(matched[4]) if matched[4] else None))
                    if _STABLE.fullmatch(part) is None:
                        qualifications.append("UNVERIFIED_BUILD")
    if all(field in _columns(log, "VER") for field in ("Maj", "Min", "Pat")):
        fields = [log.get_field("VER", field) for field in ("Maj", "Min", "Pat")]
        labels = log.get_field("VER", "FWS") if "FWS" in _columns(log, "VER") else None
        for i, values in enumerate(zip(*fields, strict=True)):
            numbers = tuple(_integer(v) for v in values)
            numeric_label = _BANNER.match(str(labels[i])) if labels is not None else None
            vehicle = numeric_label[1] if numeric_label else log.vehicle_type
            if all(v is not None for v in numbers) and vehicle is not None:
                identities.append((vehicle, int(values[0]), int(values[1]), int(values[2])))
                if numeric_label is None:
                    qualifications.append("BUILD_DETAIL_UNKNOWN")
    if not identities and log.vehicle_type is not None and log.firmware_version is not None:
        identities.append((log.vehicle_type, *log.firmware_version))
        qualifications.append("RAW_IDENTITY_UNAVAILABLE")
    if not identities:
        return False, None, qualifications, ["IDENTITY_UNAVAILABLE"]
    if any(len({row[i] for row in identities if row[i] is not None}) > 1 for i in range(4)):
        return False, None, qualifications, ["IDENTITY_CONFLICT"]
    vehicle, major, minor, _ = identities[0]
    patch = next((row[3] for row in identities if row[3] is not None), None)
    version = (major, minor, patch)
    if patch is None:
        qualifications.append("PATCH_UNKNOWN")
    elif patch > 3 and (major, minor) == (4, 7):
        qualifications.append("FUTURE_PATCH_ASSUMED")
    supported = vehicle == "ArduPlane" and (major, minor) == (4, 7)
    return supported, version, qualifications, [] if supported else ["UNSUPPORTED_FIRMWARE"]


def _message(text: str) -> tuple[str, str | None] | None:
    if text in _LITERALS:
        return _LITERALS[text], None
    for prefix, kind in _PREFIXES.items():
        if text.startswith(prefix.rstrip()):
            target = text[len(prefix) :] if text.startswith(prefix) else ""
            return (kind, target) if target.strip() else ("malformed", None)
    if text.startswith("Flight mode ") and text.endswith(" restored"):
        return "restored_claim", None
    return None


def _stream(log: LogData, source: str, diagnostics: list[str]) -> StreamEvidence:  # noqa: PLR0915
    """Decode one source locally; never merge its clock with another source."""
    # Decode schema, values and clock together so qualification cannot drift.
    # pylint: disable=too-many-locals,too-many-branches,too-many-statements
    columns = _columns(log, source)
    schema = log.schemas.get(source)
    fields_present = all(f in (columns or tuple(schema.fields if schema else ())) for f in _FIELDS[source])
    if not fields_present:
        diagnostics.append(f"{source}_FIELDS_MISSING")
    rows = log.msg_count.get(source, 0)
    if not columns:
        state = (
            EvidenceState.UNINTERPRETABLE if rows else EvidenceState.EMPTY if source in log.schemas else EvidenceState.ABSENT
        )
        return StreamEvidence(
            source,
            state,
            rows,
            0,
            chronological=False,
            schema_present=schema is not None,
            required_fields_present=fields_present,
        )
    data = log.get_message_columns(source)
    if data is None:
        return StreamEvidence(source, EvidenceState.UNINTERPRETABLE, rows, 0, chronological=False)
    rows = len(data)
    if rows == 0:
        return StreamEvidence(
            source,
            EvidenceState.EMPTY,
            0,
            0,
            chronological=True,
            schema_present=schema is not None,
            required_fields_present=fields_present,
        )
    required = _FIELDS[source]
    if any(field not in columns for field in required):
        diagnostics.append(f"{source}_FIELDS_MISSING")
    if required[0] not in columns:
        return StreamEvidence(source, EvidenceState.UNINTERPRETABLE, rows, 0, chronological=False)
    clock = _clock(log, source) and "TimeUS" in columns
    if not clock:
        diagnostics.append(f"{source}_TIME_UNQUALIFIED")
    times = log.get_field(source, "TimeUS") if clock else [None] * rows
    raw_times = log.get_field(source, "TimeUS", scaled=False) if "TimeUS" in columns else [None] * rows
    values = log.get_field(source, required[0])
    reasons = log.get_field(source, "Rsn") if source == "MODE" and "Rsn" in columns else [None] * rows
    observations: list[Observation] = []
    previous = -1.0
    chronological = clock
    usable = 0
    for ordinal, (time, raw_time, value, reason) in enumerate(zip(times, raw_times, values, reasons, strict=True)):
        timestamp = _number(time)
        if timestamp is None or timestamp < 0:
            timestamp = None
            chronological = False
        else:
            if timestamp < previous:
                chronological = False
            previous = timestamp
        kind, target = "", None
        number = _integer(value) if source != "MSG" else None
        text = str(value) if source == "MSG" else ""
        if source == "MSG":
            parsed = _message(text) if isinstance(value, str) else ("malformed", None)
            usable += isinstance(value, str)
            if parsed is None:
                continue
            kind, target = parsed
        else:
            kind = {"RCI2": "input", "MODE": "mode", "ARM": "armed"}[source] if number is not None else "malformed"
            usable += number is not None and (source != "MODE" or _integer(reason) is not None)
        event = Observation(
            source, ordinal, ordinal, kind, timestamp, _number(raw_time), number, _integer(reason), text, target, str(value)
        )
        if source == "RCI2" and chronological and observations and number is not None and observations[-1].value == number:
            observations[-1] = replace(observations[-1], last_ordinal=ordinal)
        else:
            observations.append(event)
    if not chronological:
        diagnostics.append(f"{source}_CHRONOLOGY_UNUSABLE")
    if usable < rows or any(e.kind == "malformed" for e in observations):
        diagnostics.append(f"{source}_VALUES_UNINTERPRETABLE")
    state = EvidenceState.USABLE if usable == rows else EvidenceState.PARTIAL if usable else EvidenceState.UNINTERPRETABLE
    return StreamEvidence(source, state, rows, usable, chronological, tuple(observations), schema is not None, fields_present)


def _intervals(stream: StreamEvidence) -> tuple[InputInterval, ...]:
    if not stream.chronological:
        return ()
    intervals: list[InputInterval] = []
    anchored = False
    active: InputInterval | None = None
    for event in stream.observations:
        if event.value is None:
            if active is not None:
                intervals.append(replace(active, barrier=True))
            active, anchored = None, False
        elif event.value & 3 == 1:
            if active is not None:
                intervals.append(replace(active, recovery=event))
            active, anchored = None, True
        elif event.value & 3 == 2:
            if anchored and active is None:
                active = InputInterval(event, None)
        elif active is not None:
            active = replace(active, uncertain_states=(*active.uncertain_states, event))
    if active is not None:
        intervals.append(active)
    return tuple(intervals)


def _stages(stream: StreamEvidence) -> tuple[StageSequence, ...]:
    # Keep the bounded stage transition table together.
    # pylint: disable=too-many-branches
    if not stream.chronological:
        return ()
    result: list[StageSequence] = []
    active: dict[str, list[int]] = {"short": [], "long": []}
    for event in stream.observations:
        if event.kind == "malformed" or event.time_s is None:
            for indices in active.values():
                for index in indices:
                    result[index] = replace(result[index], ambiguous=True)
                indices.clear()
        if event.kind in ("short_on", "long_on"):
            stage = event.kind.split("_")[0]
            if stage == "long":
                for index in active["short"]:
                    result[index] = replace(result[index], promoted_by=event)
                active["short"].clear()
            if active[stage]:
                for index in active[stage]:
                    result[index] = replace(result[index], ambiguous=True)
            conflict = stage == "short" and bool(active["long"])
            if conflict:
                for index in active["long"]:
                    result[index] = replace(result[index], ambiguous=True)
            result.append(StageSequence(event, ambiguous=bool(active[stage]) or conflict))
            active[stage].append(len(result) - 1)
        elif event.kind in ("short_clear", "long_clear"):
            indices = active[event.kind.split("_")[0]]
            if len(indices) == 1 and not result[indices[0]].ambiguous:
                result[indices[0]] = replace(result[indices[0]], clear=event)
            indices.clear()
    return tuple(result)


def _configuration(
    log: LogData, history: ParameterHistory, streams: tuple[StreamEvidence, ...], diagnostics: list[str]
) -> tuple[Configuration, ...]:
    if log.parameter_history is not None and log.parameter_history != history:
        diagnostics.append("PARAMETER_HISTORY_CONFLICT")
        return ()
    qualified = _clock(log, "PARM")
    if not qualified:
        diagnostics.append("PARAMETER_TIME_UNQUALIFIED")
    result: list[Configuration] = []
    for stream in streams:
        if not stream.chronological:
            continue
        for event in stream.observations:
            if event.time_s is None or event.kind not in ("short_on", "long_on", "mode"):
                continue
            for name in _SETTINGS:
                value = history.value_at(name, event.time_s) if qualified else history.initial_values.get(name)
                valid = value is not None and math.isfinite(value)
                if name not in ("RC_FS_TIMEOUT", "FS_LONG_TIMEOUT"):
                    valid = valid and value is not None and float(value).is_integer()
                bounds = {"FS_SHORT_ACTN": 4, "FS_LONG_ACTN": 5, "THR_FAILSAFE": 2, "Q_ENABLE": 2}
                if name in bounds and value is not None:
                    valid = valid and 0 <= value <= bounds[name]
                if name in ("RC_FS_TIMEOUT", "FS_LONG_TIMEOUT") and value is not None:
                    valid = valid and value >= 0
                result.append(
                    Configuration(
                        event,
                        name,
                        value if valid else None,
                        any(c.time_s == event.time_s for c in history.changes.get(name, ())),
                        time_qualified=qualified,
                        raw_value=str(value) if value is not None else None,
                    )
                )
    return tuple(result)


def _associations(
    streams: tuple[StreamEvidence, ...],
    intervals: tuple[InputInterval, ...],
    stages: tuple[StageSequence, ...],
    history: ParameterHistory,
) -> tuple[Association, ...]:
    # Association policy stays at this single feature-local decision point.
    # pylint: disable=too-many-locals
    result: list[Association] = []
    modes = streams[2].observations if streams[2].chronological else ()
    for stream in streams[1:3]:
        if not stream.chronological:
            continue
        for event in stream.observations:
            if event.time_s is None or event.kind == "malformed":
                continue
            owners = [
                i
                for i, span in enumerate(intervals)
                if span.start.time_s is not None
                and span.recovery is not None
                and span.recovery.time_s is not None
                and not span.barrier
                and span.start.time_s < event.time_s < span.recovery.time_s
            ]
            if len(owners) != 1:
                continue
            owner = owners[0]
            match = None
            lower = intervals[owner].start.time_s
            sequence = next((s for s in stages if s.onset == event), None)
            if sequence is not None and not sequence.ambiguous and event.kind == "long_on":
                predecessor = [
                    s
                    for s in stages
                    if s.promoted_by == event
                    and not s.ambiguous
                    and s.onset.time_s is not None
                    and lower is not None
                    and lower < s.onset.time_s < event.time_s
                ]
                lower = predecessor[0].onset.time_s if len(predecessor) == 1 else None
            if sequence is not None and not sequence.ambiguous and lower is not None:
                candidates = [m for m in modes if m.time_s is not None and lower < m.time_s < event.time_s]
                competing = [
                    e
                    for e in streams[1].observations
                    if e != event
                    and e.time_s is not None
                    and lower < e.time_s < event.time_s
                    and e.kind in ("short_on", "long_on", "malformed")
                ]
                boundary = any(m.time_s in (lower, event.time_s) for m in modes)
                if (
                    not boundary
                    and len(candidates) == 1
                    and candidates[0].kind == "mode"
                    and candidates[0].reason == 3
                    and not competing
                ):
                    candidate = candidates[0]
                    names = {0: "MANUAL", 1: "CIRCLE", 5: "FBWA", 6: "FBWB", 10: "AUTO", 11: "RTL"}
                    if event.target is None or names.get(candidate.value or 0) == event.target.upper():
                        match = candidate
            stable = match is not None and not any(
                lower is not None and lower <= c.time_s <= event.time_s
                for name in _SETTINGS
                for c in history.changes.get(name, ())
            )
            result.append(Association(event, owner, match, stable))
    return tuple(result)


class PlaneRCFailsafeDetector:  # pylint: disable=too-few-public-methods
    """Expose independent evidence through one deterministic RC-local interface."""

    @staticmethod
    def detect(log_data: LogData, parameter_history: ParameterHistory) -> PlaneRCFailsafeEvidence:
        """Inspect existing parsed data without mutating it or inferring a passed test."""
        supported, version, qualifications, diagnostics = _identity(log_data)
        if not supported:
            return PlaneRCFailsafeEvidence(
                supported=False,
                version=version,
                qualifications=tuple(dict.fromkeys(qualifications)),
                diagnostics=tuple(diagnostics),
            )
        streams = tuple(_stream(log_data, source, diagnostics) for source in _FIELDS)
        intervals = _intervals(streams[0])
        stages = _stages(streams[1])
        configuration = _configuration(log_data, parameter_history, streams, diagnostics)
        associations = _associations(streams, intervals, stages, parameter_history)
        if "PARAMETER_HISTORY_CONFLICT" in diagnostics or "PARAMETER_TIME_UNQUALIFIED" in diagnostics:
            associations = tuple(replace(a, configuration_stable=False) for a in associations)
        associations = tuple(
            replace(
                a,
                configuration_stable=a.configuration_stable
                and all(
                    any(
                        c.observation == a.observation
                        and c.name == name
                        and c.value is not None
                        and not c.ambiguous
                        and c.time_qualified
                        and (name != "Q_ENABLE" or c.value == 0)
                        for c in configuration
                    )
                    for name in ("FS_SHORT_ACTN" if a.observation.kind == "short_on" else "FS_LONG_ACTN", "Q_ENABLE")
                ),
            )
            if a.mode is not None
            else a
            for a in associations
        )
        return PlaneRCFailsafeEvidence(
            supported=True,
            version=version,
            qualifications=tuple(dict.fromkeys(qualifications)),
            diagnostics=tuple(dict.fromkeys(diagnostics)),
            streams=streams,
            intervals=intervals,
            stages=stages,
            configuration=configuration,
            associations=associations,
        )
