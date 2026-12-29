"""
Availability and flat recorded evidence for Plane RC failsafe analysis.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2026 Donald Smith

SPDX-License-Identifier: GPL-3.0-or-later
"""

from ardupilot_methodic_configurator import _
from ardupilot_methodic_configurator.log_analysis.data_model_availability_base import (
    BaseLogAnalysisModel,
    BaseLogAvailabilityModel,
)
from ardupilot_methodic_configurator.log_analysis.data_model_log_analysis_context import LogAnalysisContext
from ardupilot_methodic_configurator.log_analysis.data_model_log_analysis_result import LogAnalysis, LogAnalysisResult
from ardupilot_methodic_configurator.log_analysis.data_model_log_availability import (
    AvailabilityIssue,
    LogAvailabilityResult,
    LogAvailabilityState,
)
from ardupilot_methodic_configurator.log_analysis.data_model_log_data import LogData
from ardupilot_methodic_configurator.log_analysis.data_model_plane_rc_failsafe import (
    EvidenceState,
    PlaneRCFailsafeDetector,
    PlaneRCFailsafeEvidence,
)


def _evaluate(log: LogData, context: LogAnalysisContext) -> tuple[LogAvailabilityResult, PlaneRCFailsafeEvidence]:
    """Own applicability and evidence policy in one place for both entry points."""
    facts = PlaneRCFailsafeDetector.detect(log, context.parameter_history)
    name = _("Plane RC Failsafe Analysis")
    if not facts.supported:
        ordinary_skip = facts.diagnostics == ("UNSUPPORTED_FIRMWARE",)
        reason = (
            _("Plane RC Failsafe Analysis supports ArduPlane 4.7.x only.")
            if ordinary_skip
            else _("Firmware identity cannot support Plane RC failsafe interpretation.")
        )
        return LogAvailabilityResult(
            False,  # noqa: FBT003
            LogAvailabilityState.INFO if ordinary_skip else LogAvailabilityState.WARNING,
            reason,
            [] if ordinary_skip else [AvailabilityIssue(reason)],
            name,
        ), facts
    useful = any(
        s.interpretable_rows > 0 or (s.source == "MSG" and any(e.kind != "malformed" for e in s.observations))
        for s in facts.streams[:3]
    )
    partial = any(
        s.state in (EvidenceState.PARTIAL, EvidenceState.UNINTERPRETABLE)
        or any(e.kind == "malformed" for e in s.observations)
        or (s.rows > 0 and not s.chronological)
        for s in facts.streams[:3]
    )
    reason = (
        _("RC failsafe evidence is available; review its limits.")
        if useful
        else (
            _("RC records are present but cannot be interpreted.")
            if any(s.rows for s in facts.streams[:3])
            else _("RC records are absent or empty; no RC conclusion is possible.")
        )
    )
    return LogAvailabilityResult(
        useful,
        LogAvailabilityState.WARNING if partial or not useful else LogAvailabilityState.INFO,
        reason,
        [] if useful else [AvailabilityIssue(reason)],
        name,
    ), facts


_MESSAGES = {
    "short_on": lambda: _("Short RC failsafe recorded."),
    "long_on": lambda: _("Long RC failsafe recorded."),
    "short_clear": lambda: _("Short RC failsafe cleared."),
    "long_clear": lambda: _("Long RC failsafe cleared."),
    "latch_on": lambda: _("RC failsafe-on message recorded."),
    "latch_off": lambda: _("RC failsafe-off message recorded."),
    "restored_claim": lambda: _("Firmware reported mode restoration; verify actual mode evidence."),
    "malformed": lambda: _("A recorded RC observation could not be interpreted."),
}


def _source_rows(
    facts: PlaneRCFailsafeEvidence, owners: dict[tuple[str, int], int], stage_groups: dict[int, str]
) -> list[LogAnalysis]:
    """Project source observations without conflating recovery and stage clearance."""
    rows: list[LogAnalysis] = []
    for stream in facts.streams[:3]:
        for event in stream.observations:
            if event.source == "RCI2":
                if event in [span.start for span in facts.intervals] or event in [span.recovery for span in facts.intervals]:
                    continue
                if event.value is not None and event.value & 3 == 1:
                    continue
                rows.append(
                    LogAnalysis(
                        _("RC input state observed."),
                        timestamp_us=event.time_s * 1e6 if stream.chronological and event.time_s is not None else None,
                        evidence={
                            "source_row": float(event.ordinal),
                            **({"Flags": float(event.value)} if event.value is not None else {}),
                            **(
                                {"recorded_time_s": event.time_s}
                                if not stream.chronological and event.time_s is not None
                                else {}
                            ),
                        },
                        group=_("Additional observations") if stream.chronological else _("Untimed observations"),
                        severity="informational",
                        source="RCI2",
                    )
                )
                continue
            owner = owners.get((event.source, event.ordinal))
            group = _("Event {number}").format(number=owner + 1) if owner is not None else _("Additional observations")
            group = stage_groups.get(event.ordinal, group) if event.source == "MSG" else group
            if any(stage.onset == event for stage in facts.stages) or (
                event.kind == "restored_claim" and event.ordinal not in stage_groups
            ):
                continue  # Stage summaries own onsets; standalone restoration claims are not actual responses.
            if not stream.chronological:
                group = _("Untimed observations")
            if event.kind == "mode":
                if event.reason not in (3, 48):
                    continue
                message = (
                    _("Mode {mode} entered for radio failsafe.")
                    if event.reason == 3
                    else _("Mode {mode} entered for RC failsafe recovery.")
                ).format(
                    mode={0: "MANUAL", 1: "CIRCLE", 5: "FBWA", 11: "RTL"}.get(
                        event.value if event.value is not None else -1, str(event.value)
                    )
                )
            else:
                message = _MESSAGES[event.kind]()
            rows.append(
                LogAnalysis(
                    message,
                    timestamp_us=event.time_s * 1e6 if stream.chronological and event.time_s is not None else None,
                    evidence={"recorded_time_s": event.time_s}
                    if not stream.chronological and event.time_s is not None
                    else None,
                    group=group,
                    severity="informational",
                    source=event.source,
                )
            )
        if (
            stream.state in (EvidenceState.PARTIAL, EvidenceState.UNINTERPRETABLE)
            or any(e.kind == "malformed" for e in stream.observations)
            or (stream.rows and not stream.chronological)
        ):
            rows.append(
                LogAnalysis(
                    _("{source} evidence has unreadable values or timing; associations may be unavailable.").format(
                        source=stream.source
                    ),
                    group=_("Evidence limits"),
                    severity="warning",
                )
            )
        elif not stream.rows:
            rows.append(
                LogAnalysis(
                    _("{source} observations are unavailable; other recorded evidence remains useful.").format(
                        source=stream.source
                    ),
                    group=_("Evidence limits"),
                    severity="informational",
                )
            )
    return rows


def _action_names() -> dict[str, dict[int, str]]:
    """Translate whole setting names without putting enumeration syntax in the display."""
    return {
        "FS_SHORT_ACTN": {0: _("Best guess"), 1: _("CIRCLE"), 2: _("FBWA"), 3: _("Disabled"), 4: _("FBWB")},
        "FS_LONG_ACTN": {0: _("Continue"), 1: _("RTL"), 2: _("Glide"), 3: _("Parachute"), 4: _("AUTO"), 5: _("AUTOLAND")},
        "Q_ENABLE": {0: _("Disabled"), 1: _("Enabled"), 2: _("VTOL AUTO enabled")},
    }


def _setting_name(name: str, value: float | None, raw: str | None) -> str:
    if value is None:
        return _("Unknown action ({value})").format(value=raw) if raw is not None else _("unknown")
    return _action_names()[name].get(int(value), raw or _("unknown"))


def _configuration_rows(facts: PlaneRCFailsafeEvidence) -> list[LogAnalysis]:
    """Keep stable context concise, retaining changed or uncertain historical values."""
    rows: list[LogAnalysis] = []
    seen: dict[str, tuple[object, ...]] = {}
    labels = {
        "FS_SHORT_ACTN": _("Short failsafe action"),
        "FS_LONG_ACTN": _("Long failsafe action"),
        "Q_ENABLE": _("QuadPlane"),
    }
    for setting in facts.configuration:
        if setting.observation.kind not in ("short_on", "long_on") or setting.name not in labels:
            continue
        signature = (setting.value, setting.raw_value, setting.ambiguous, setting.time_qualified)
        previous = seen.get(setting.name)
        seen[setting.name] = signature
        uncertain = setting.ambiguous or not setting.time_qualified
        action = "FS_SHORT_ACTN" if setting.observation.kind == "short_on" else "FS_LONG_ACTN"
        if setting.name != "Q_ENABLE":
            # This stage's action is shown with its response; retain changes to the other action separately.
            if setting.name == action or (not uncertain and (previous is None or previous == signature)):
                continue
        elif not uncertain and ((previous is None and setting.value in (0.0, 1.0, 2.0)) or previous == signature):
            continue
        message = (
            _("{parameter}: {value}") if not uncertain else _("{parameter}: {value}; historical applicability uncertain.")
        )
        rows.append(
            LogAnalysis(
                message.format(
                    parameter=labels[setting.name], value=_setting_name(setting.name, setting.value, setting.raw_value)
                ),
                timestamp_us=setting.observation.time_s * 1e6 if setting.observation.time_s is not None else None,
                evidence={setting.name: setting.value} if setting.value is not None else None,
                group=_("Logged configuration"),
                severity="informational",
            )
        )
    return rows


def _stage_rows(facts: PlaneRCFailsafeEvidence, stage_groups: dict[int, str]) -> list[LogAnalysis]:
    """Separate configured intent from an independently corroborated actual response."""
    rows: list[LogAnalysis] = []
    for stage in facts.stages:
        action = "FS_SHORT_ACTN" if stage.onset.kind == "short_on" else "FS_LONG_ACTN"
        setting = next((c for c in facts.configuration if c.observation == stage.onset and c.name == action), None)
        association = next((a for a in facts.associations if a.observation == stage.onset), None)
        title = _("Short failsafe") if action == "FS_SHORT_ACTN" else _("Long failsafe")
        configured = _setting_name(action, setting.value, setting.raw_value) if setting is not None else _("unknown")
        response = _("No matching mode transition recorded")
        numeric: dict[str, float] = {"stage_message_row": float(stage.onset.ordinal)}
        if association is not None and association.mode is not None:
            mode = association.mode.value
            response = {0: "MANUAL", 1: "CIRCLE", 5: "FBWA", 6: "FBWB", 10: "AUTO", 11: "RTL"}.get(
                mode if mode is not None else -1, str(mode)
            )
            if mode is not None:
                numeric["observed_mode"] = float(mode)
            if association.mode.time_s is not None:
                numeric["observed_response_time_s"] = association.mode.time_s
        if setting is not None and setting.value is not None:
            numeric[action] = setting.value
        uncertain = (
            stage.ambiguous
            or setting is None
            or setting.ambiguous
            or not setting.time_qualified
            or (association is not None and association.mode is not None and not association.configuration_stable)
        )
        message = (
            _("{stage} — Configured action: {configured}; Observed response: {response}.")
            if not uncertain
            else _(
                "{stage} — Configured action: {configured} (historical applicability uncertain); "
                "Observed response: {response}."
            )
        )
        rows.append(
            LogAnalysis(
                message.format(stage=title, configured=configured, response=response),
                timestamp_us=stage.onset.time_s * 1e6 if stage.onset.time_s is not None else None,
                group=stage_groups.get(stage.onset.ordinal, _("Additional observations")),
                severity="informational",
                evidence=numeric,
                source="MSG",
            )
        )
    return rows


class PlaneRCFailsafeAvailabilityModel(BaseLogAvailabilityModel):
    """Expose supported evidence without counting optional absence as a problem."""

    def check(self) -> LogAvailabilityResult:
        return _evaluate(
            self.log_data,
            LogAnalysisContext(
                parameters=self.parameters,
                configuration_steps=self.configuration_steps,
                parameter_history=self.history,
            ),
        )[0]

    def __init__(self, log_data: LogData, context: LogAnalysisContext) -> None:
        super().__init__(log_data, context)
        self.history = context.parameter_history


class PlaneRCFailsafeAnalysis(BaseLogAnalysisModel):
    """Project independent facts into existing timestamped single-level results."""

    supports_analysis_without_telemetry = True

    def __init__(self, log_data: LogData, context: LogAnalysisContext) -> None:
        super().__init__(log_data, context)
        self.context = context

    def analyse(self) -> LogAnalysisResult:  # pylint: disable=too-many-locals,too-many-branches
        availability, facts = _evaluate(self.log_data, self.context)
        if not availability.available:
            return LogAnalysisResult(available=False, outcomes=[], name=availability.name, reason=availability.reason)
        rows: list[LogAnalysis] = []
        owners = {(a.observation.source, a.observation.ordinal): a.interval for a in facts.associations}
        stage_groups = {}
        for i, stage in enumerate(facts.stages):
            owner = owners.get((stage.onset.source, stage.onset.ordinal))
            group = (
                _("Event {number}").format(number=owner + 1)
                if owner is not None
                else _("Stage sequence {number}").format(number=i + 1)
            )
            stage_groups[stage.onset.ordinal] = group
            if stage.clear is not None:
                stage_groups[stage.clear.ordinal] = group
        for i, span in enumerate(facts.intervals):
            group = _("Event {number}").format(number=i + 1)
            rows.append(
                LogAnalysis(
                    _("RC-input failsafe condition observed."),
                    timestamp_us=span.start.time_s * 1e6 if span.start.time_s is not None else None,
                    group=group,
                    severity="informational",
                    source="RCI2",
                )
            )
            if span.recovery is not None:
                rows.append(
                    LogAnalysis(
                        _("Valid RC input observed again."),
                        timestamp_us=span.recovery.time_s * 1e6 if span.recovery.time_s is not None else None,
                        group=group,
                        severity="informational",
                        source="RCI2",
                    )
                )
                if span.elapsed_s is not None:
                    message = (
                        _("Failsafe to recovery: {seconds:.1f} s; intervening states are uncertain.")
                        if span.continuity_uncertain
                        else _("Failsafe to recovery: {seconds:.1f} s; this is not confirmed continuous RF loss.")
                    )
                    rows.append(
                        LogAnalysis(
                            message.format(seconds=span.elapsed_s),
                            group=group,
                            severity="informational",
                            evidence={"assertion_to_valid_input_elapsed_s": span.elapsed_s},
                        )
                    )
            else:
                rows.append(
                    LogAnalysis(_("No subsequent valid-input observation confirms recovery."), group=group, severity="warning")
                )
        rows.extend(_source_rows(facts, owners, stage_groups))
        if any(stage.clear is None and stage.promoted_by is None for stage in facts.stages):
            rows.append(
                LogAnalysis(
                    _("Some stage entries have no uniquely paired clearance; these sequences remain unconfirmed."),
                    group=_("Evidence limits"),
                    severity="warning",
                )
            )
        if any(code.startswith("PARAMETER_") for code in facts.diagnostics):
            rows.append(
                LogAnalysis(
                    _("Logged configuration provenance or timing cannot support event-time interpretation."),
                    group=_("Evidence limits"),
                    severity="warning",
                )
            )
        timed_sources: dict[float, set[str]] = {}
        for stream in facts.streams[:3]:
            for event in stream.observations:
                if event.time_s is not None:
                    timed_sources.setdefault(event.time_s, set()).add(event.source)
        if any(len(sources) > 1 for sources in timed_sources.values()):
            rows.append(
                LogAnalysis(
                    _("Coincident timestamps from different sources do not establish their causal order."),
                    group=_("Evidence limits"),
                    severity="informational",
                )
            )
        if facts.qualifications:
            rows.append(
                LogAnalysis(
                    _(
                        "Firmware build or patch compatibility is qualified; source verification covers "
                        "stable ArduPlane 4.7.0-4.7.3."
                    ),
                    group=_("Evidence limits"),
                    severity="informational",
                )
            )
        rows.extend(_configuration_rows(facts))
        rows.extend(_stage_rows(facts, stage_groups))
        # Qualified timeline first; untimed source observations retain encounter order, limits last.
        rows.sort(key=lambda row: (row.group == _("Evidence limits"), row.timestamp_us is None, row.timestamp_us or 0))
        history = self.context.parameter_history
        q_values = {
            float(c.value)
            for c in facts.configuration
            if c.name == "Q_ENABLE" and c.value is not None and c.value in (1.0, 2.0)
        }
        if "PARAMETER_HISTORY_CONFLICT" not in facts.diagnostics:
            q_values.update(
                float(v)
                for v in (history.initial_values.get("Q_ENABLE"), *(c.value for c in history.changes.get("Q_ENABLE", ())))
                if v is not None and v in (1.0, 2.0)
            )
        if q_values:
            rows.insert(
                0,
                LogAnalysis(
                    _("QuadPlane-specific failsafe behaviour is not assessed."),
                    group=_("Scope"),
                    severity="warning",
                    evidence={f"recorded_Q_ENABLE_{value:g}": value for value in sorted(q_values)},
                ),
            )
        rows.append(
            LogAnalysis(
                _("Observed events do not certify a successful deliberate test or safe airborne RTL."),
                group=_("Evidence limits"),
                severity="informational",
            )
        )
        reason = (
            _("Recorded RC evidence is shown below.")
            if facts.intervals
            or facts.streams[1].observations
            or any(e.reason in (3, 48) for e in facts.streams[2].observations)
            else _("No RC failsafe episode observed in the interpretable evidence.")
        )
        if availability.state == LogAvailabilityState.WARNING:
            reason = _("RC evidence is incomplete or cannot be fully interpreted.")
        return LogAnalysisResult(available=True, outcomes=rows, name=availability.name, reason=reason)
