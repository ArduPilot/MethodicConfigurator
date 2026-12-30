"""
AMC-native evidence detection for fixed-wing ArduPlane AUTOTUNE.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2026 Donald Smith

SPDX-License-Identifier: GPL-3.0-or-later

Inspired by APT's evidence distinctions; implemented against AMC LogData.
No gain, persistence, flight-window or tuning-quality inference is performed.
Firmware contract: Plane-4.7.2 ArduPlane/control_modes.cpp and
libraries/APM_Control/AP_AutoTune.cpp (also source-verified at 4.7.0/1/3).
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from enum import IntEnum, StrEnum
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from ardupilot_methodic_configurator.log_analysis.data_model_log_data import LogData


class PlaneAutotuneAxis(IntEnum):
    """AP_AutoTune::ATType, verified in Plane 4.7.0 through 4.7.3."""

    ROLL = 0
    PITCH = 1
    YAW = 2


class EvidenceState(StrEnum):
    """Usability of one independent evidence stream."""

    MISSING = "missing"
    VALID = "valid"
    INVALID = "invalid"


class SessionTermination(StrEnum):
    """Observed stop versus analyser-defined censoring; none implies success."""

    STOP_OBSERVED = "stop_observed"
    RESTARTED = "restarted"
    STOP_NOT_OBSERVED = "stop_not_observed"


@dataclass(frozen=True)
class PlaneAutotuneEvent:
    """One observation; ordinal orders rows only within its source family."""

    time_s: float
    ordinal: int
    source: str
    kind: str
    axis: PlaneAutotuneAxis | None = None
    selected_axes: tuple[PlaneAutotuneAxis, ...] | None = None


@dataclass
class PlaneAutotuneAxisEvidence:
    """None count means unavailable records; zero means no records assigned to the session."""

    activity_count: int | None = None  # Observed ATRP records, not accepted learning updates.
    milestones: list[PlaneAutotuneEvent] = field(default_factory=list)


@dataclass
class PlaneAutotuneSession:  # pylint: disable=too-many-instance-attributes
    """A MSG-delimited session; an open interval has no invented end."""

    number: int
    start: PlaneAutotuneEvent
    end: PlaneAutotuneEvent | None = None
    termination: SessionTermination = SessionTermination.STOP_NOT_OBSERVED
    selected_axes: tuple[PlaneAutotuneAxis, ...] | None = None
    selection_ambiguous: bool = False
    axes: dict[PlaneAutotuneAxis, PlaneAutotuneAxisEvidence] = field(
        default_factory=lambda: {axis: PlaneAutotuneAxisEvidence() for axis in PlaneAutotuneAxis}
    )
    events: list[PlaneAutotuneEvent] = field(default_factory=list)


@dataclass
class PlaneAutotuneEvidence:
    """Independent evidence, not a success/failure or availability-wrapper result."""

    firmware_supported: bool
    qualifications: list[str] = field(default_factory=list)
    issues: list[str] = field(default_factory=list)
    message_state: EvidenceState = EvidenceState.MISSING
    activity_state: EvidenceState = EvidenceState.MISSING
    sessions: list[PlaneAutotuneSession] = field(default_factory=list)
    unassigned: list[PlaneAutotuneEvent] = field(default_factory=list)


def _add_diagnostic(codes: list[str], code: str) -> None:
    """Bound diagnostic accumulation while preserving first-observed order."""
    if code not in codes:
        codes.append(code)


def _number(value: object) -> float | None:
    try:
        number = float(value)  # type: ignore[arg-type]
    except (TypeError, ValueError, OverflowError):
        return None
    return number if math.isfinite(number) else None


def _fields(log_data: LogData, source: str, fields: tuple[str, ...]) -> bool:
    columns = log_data.get_message_columns(source)
    return columns is not None and set(fields).issubset(columns.dtype.names or ())


_VERSION_PREFIX = r"(ArduPlane|ArduCopter|ArduRover|ArduSub|AntennaTracker|Blimp) V(\d+)\.(\d+)(?:\.(\d+))?(?=$|[- (])"
_MSG_IDENTITY = re.compile(_VERSION_PREFIX + r"(?:-(?:dev|alpha|beta|rc)\d*)?(?: \([0-9a-fA-F]+\))?")


def _firmware_conflicts(log_data: LogData, version: tuple[int, int, int]) -> bool:
    """Compare recognized log identities without guessing missing/custom provenance."""
    if _fields(log_data, "VER", ("FWS",)):
        for label in log_data.get_field("VER", "FWS"):
            identity = re.match(_VERSION_PREFIX, str(label).strip())
            if identity and (
                identity[1] != "ArduPlane"
                or any(
                    int(value) != version[index] for index, value in enumerate(identity.group(2, 3, 4)) if value is not None
                )
            ):
                return True
    if _fields(log_data, "VER", ("Maj", "Min", "Pat")):
        for row in zip(*(log_data.get_field("VER", field_name) for field_name in ("Maj", "Min", "Pat")), strict=True):
            values = [_number(value) for value in row]
            if (
                all(value is not None and value.is_integer() and 0 <= value <= 255 for value in values)
                and tuple(values) != version
            ):
                return True
    explicit_versions: list[tuple[str, ...]] = []
    if _fields(log_data, "MSG", ("Message",)):
        for text in log_data.get_field("MSG", "Message"):
            active, separator, original = str(text).strip().partition(" [")
            identity = _MSG_IDENTITY.fullmatch(active)
            if identity is None:
                continue
            identities = [identity]
            if separator:
                original_identity = _MSG_IDENTITY.fullmatch(original[:-1]) if original.endswith("]") else None
                if original_identity is None:
                    continue
                identities.append(original_identity)
            explicit_versions.extend(tuple(value for value in item.group(2, 3, 4) if value is not None) for item in identities)
            compare_patch = _fields(log_data, "VER", ("Maj", "Min", "Pat")) or bool(
                explicit_versions and len(explicit_versions[0]) == 3
            )
            if any(
                item[1] != "ArduPlane"
                or any(
                    int(value) != version[index]
                    for index, value in enumerate(item.group(2, 3, 4))
                    if value is not None and (index < 2 or compare_patch)
                )
                for item in identities
            ):
                return True
    return any(
        any(a != b for a, b in zip(left, right, strict=False)) for left in explicit_versions for right in explicit_versions
    )


def _firmware(log_data: LogData, result: PlaneAutotuneEvidence) -> None:
    """Family support is distinct from source-verified patch/build identity."""
    version = log_data.firmware_version
    result.firmware_supported = log_data.vehicle_type == "ArduPlane" and version is not None and version[:2] == (4, 7)
    if not result.firmware_supported:
        _add_diagnostic(result.issues, "UNSUPPORTED_OR_UNIDENTIFIED_FIRMWARE")
        return
    if version is not None and version[2] not in (0, 1, 2, 3):
        _add_diagnostic(result.qualifications, "FUTURE_47_PATCH_COMPATIBILITY_ASSUMED")
    if version is not None and _firmware_conflicts(log_data, version):
        result.firmware_supported = False
        _add_diagnostic(result.issues, "CONFLICTING_FIRMWARE_IDENTITY")
    if not _fields(log_data, "VER", ("FWS",)):
        _add_diagnostic(result.qualifications, "BUILD_IDENTITY_UNAVAILABLE")
        return
    texts = log_data.get_field("VER", "FWS")
    for text in texts:
        label = str(text).strip()
        # Numeric identity deliberately does not certify prerelease/custom semantics.
        if version is not None:
            expected = "ArduPlane V" + ".".join(map(str, version))
            if label == "ArduPlane V4.7.0-beta7 (97775f82)":
                _add_diagnostic(result.qualifications, "AUDITED_PRERELEASE_97775F82")
            elif re.fullmatch(re.escape(expected) + r"(?: \([0-9a-fA-F]+\))?", label) is None:
                _add_diagnostic(result.qualifications, "UNVERIFIED_PRERELEASE_OR_CUSTOM_BUILD")
    if len(texts) == 0:
        _add_diagnostic(result.qualifications, "BUILD_IDENTITY_UNAVAILABLE")


def _message(text: str, time_s: float, ordinal: int) -> PlaneAutotuneEvent | None:
    if text == "Autotuning not allowed in this mode!":
        return None
    for literal, kind in (("Started autotune", "start"), ("Stopped autotune", "stop")):
        if text == literal:
            return PlaneAutotuneEvent(time_s, ordinal, "MSG", kind)
    for axis in PlaneAutotuneAxis:
        if text == f"{axis.name.title()}: Finished":
            return PlaneAutotuneEvent(time_s, ordinal, "MSG", "finished", axis)
    if text == "Autotuning" or text.startswith("Autotuning "):
        words = text.removeprefix("Autotuning").split()
        names = {axis.name.lower(): axis for axis in PlaneAutotuneAxis}
        selection = tuple(names[word] for word in words) if all(word in names for word in words) else None
        if selection is not None and len(set(selection)) != len(selection):
            selection = None
        return PlaneAutotuneEvent(time_s, ordinal, "MSG", "selection", selected_axes=selection)
    return None


class PlaneAutotuneDetector:  # pylint: disable=too-few-public-methods
    """Detect log-wide facts using scaled seconds, without cross-family ordering."""

    @classmethod
    def detect(cls, log_data: LogData) -> PlaneAutotuneEvidence:
        """Consume loaded arrays without mutation, parsing, FC access or recommendations."""
        result = PlaneAutotuneEvidence(firmware_supported=False)
        _firmware(log_data, result)
        if not result.firmware_supported:
            return result
        messages = cls._stream(log_data, "MSG", result)
        activity = cls._stream(log_data, "ATRP", result)
        if result.message_state is EvidenceState.VALID:
            cls._sessions(messages, result)
        else:
            result.unassigned.extend(messages)
        if result.activity_state is EvidenceState.VALID:
            cls._activity(activity, result)
        else:
            result.unassigned.extend(activity)
        return result

    @staticmethod
    def _stream(log_data: LogData, source: str, result: PlaneAutotuneEvidence) -> list[PlaneAutotuneEvent]:
        fields = ("TimeUS", "Message" if source == "MSG" else "Axis")
        state = EvidenceState.MISSING
        events: list[PlaneAutotuneEvent] = []
        if _fields(log_data, source, fields):
            state = EvidenceState.VALID
            previous = -1.0
            times = log_data.get_field(source, "TimeUS")
            values = log_data.get_field(source, fields[1])
            for ordinal, (timestamp, value) in enumerate(zip(times, values, strict=True)):
                time_s = _number(timestamp)
                if time_s is None or time_s < 0:
                    state = EvidenceState.INVALID
                    _add_diagnostic(result.issues, f"{source}_INVALID_OR_DECREASING_TIME")
                    continue
                if time_s < previous:
                    state = EvidenceState.INVALID
                    _add_diagnostic(result.issues, f"{source}_INVALID_OR_DECREASING_TIME")
                previous = time_s
                if source == "MSG":
                    event = _message(str(value).strip(), time_s, ordinal)
                    if event is not None:
                        events.append(event)
                else:
                    axis = _number(value)
                    if axis is None or axis not in (0, 1, 2):
                        state = EvidenceState.INVALID
                        _add_diagnostic(result.issues, "ATRP_INVALID_AXIS")
                    else:
                        events.append(PlaneAutotuneEvent(time_s, ordinal, source, "activity", PlaneAutotuneAxis(int(axis))))
        else:
            _add_diagnostic(result.issues, f"{source}_REQUIRED_FIELDS_UNAVAILABLE")
        if source == "MSG":
            result.message_state = state
        else:
            result.activity_state = state
        return events

    @staticmethod
    def _sessions(events: list[PlaneAutotuneEvent], result: PlaneAutotuneEvidence) -> None:
        opened: PlaneAutotuneSession | None = None
        for event in events:
            if event.kind == "start":
                if opened is not None:
                    opened.end = event
                    opened.termination = SessionTermination.RESTARTED
                opened = PlaneAutotuneSession(len(result.sessions) + 1, event, events=[event])
                result.sessions.append(opened)
            elif event.kind == "stop" and opened is not None:
                opened.end = event
                opened.termination = SessionTermination.STOP_OBSERVED
                opened.events.append(event)
                opened = None
            elif opened is None:
                result.unassigned.append(event)
            else:
                opened.events.append(event)
                if event.kind == "finished" and event.axis is not None:
                    opened.axes[event.axis].milestones.append(event)
                elif event.kind == "selection":
                    selected = event.selected_axes
                    if selected is None or (opened.selected_axes is not None and set(opened.selected_axes) != set(selected)):
                        opened.selection_ambiguous = True
                        opened.selected_axes = None
                        _add_diagnostic(result.issues, "SELECTION_AMBIGUOUS")
                    elif not opened.selection_ambiguous:
                        opened.selected_axes = selected

    @staticmethod
    def _activity(events: list[PlaneAutotuneEvent], result: PlaneAutotuneEvidence) -> None:
        for session in result.sessions:
            for evidence in session.axes.values():
                evidence.activity_count = 0
        boundaries = {session.start.time_s for session in result.sessions}
        boundaries.update(session.end.time_s for session in result.sessions if session.end is not None)
        for event in events:
            if event.time_s in boundaries:
                result.unassigned.append(event)
                _add_diagnostic(result.issues, "ATRP_BOUNDARY_ORDER_AMBIGUOUS")
                continue
            owner = next(
                (
                    session
                    for session in result.sessions
                    if session.start.time_s < event.time_s and (session.end is None or event.time_s < session.end.time_s)
                ),
                None,
            )
            if owner is None or event.axis is None:
                result.unassigned.append(event)
            else:
                count = owner.axes[event.axis].activity_count
                owner.axes[event.axis].activity_count = (count or 0) + 1
