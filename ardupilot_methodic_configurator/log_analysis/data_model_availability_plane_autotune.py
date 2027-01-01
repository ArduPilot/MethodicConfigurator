"""
Availability and pilot-facing evidence for Plane AUTOTUNE Analysis.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2026 Donald Smith

SPDX-License-Identifier: GPL-3.0-or-later
"""

from typing import TYPE_CHECKING

from ardupilot_methodic_configurator import _
from ardupilot_methodic_configurator.log_analysis.data_model_availability_base import (
    BaseLogAnalysisModel,
    BaseLogAvailabilityModel,
)
from ardupilot_methodic_configurator.log_analysis.data_model_log_analysis_result import LogAnalysis, LogAnalysisResult
from ardupilot_methodic_configurator.log_analysis.data_model_log_availability import (
    AvailabilityIssue,
    LogAvailabilityResult,
    LogAvailabilityState,
)
from ardupilot_methodic_configurator.log_analysis.data_model_plane_autotune import (
    EvidenceState,
    PlaneAutotuneAxis,
    PlaneAutotuneDetector,
    PlaneAutotuneEvent,
    PlaneAutotuneEvidence,
    PlaneAutotuneSession,
    SessionTermination,
)

if TYPE_CHECKING:
    from ardupilot_methodic_configurator.log_analysis.data_model_log_data import LogData


def _axis_name(axis: PlaneAutotuneAxis) -> str:
    return {PlaneAutotuneAxis.ROLL: _("Roll"), PlaneAutotuneAxis.PITCH: _("Pitch"), PlaneAutotuneAxis.YAW: _("Yaw")}[axis]


def _diagnostics(evidence: PlaneAutotuneEvidence, *, no_observations: bool = False) -> list[str]:
    """Collapse repeated detector codes into distinct translated, actionable limits."""
    messages = {
        "UNSUPPORTED_OR_UNIDENTIFIED_FIRMWARE": _("This analysis supports identified ArduPlane 4.7.x firmware only."),
        "CONFLICTING_FIRMWARE_IDENTITY": _("Logged firmware identities conflict; AUTOTUNE interpretation is unavailable."),
        "BUILD_IDENTITY_UNAVAILABLE": _("Detailed firmware build identity is unavailable."),
        "UNVERIFIED_PRERELEASE_OR_CUSTOM_BUILD": _(
            "This prerelease or custom build has not been source-verified for this analysis."
        ),
        "FUTURE_47_PATCH_COMPATIBILITY_ASSUMED": _(
            "AUTOTUNE analysis has not yet been verified against this firmware version."
        ),
        "MSG_REQUIRED_FIELDS_UNAVAILABLE": _(
            "Session messages are unavailable; session boundaries and completion may be missing."
        ),
        "ATRP_REQUIRED_FIELDS_UNAVAILABLE": _(
            "Axis AUTOTUNE records are unavailable; completion messages can still be reported."
        ),
        "MSG_INVALID_OR_DECREASING_TIME": _(
            "Session messages contain invalid or backward times; observations cannot be assigned to sessions."
        ),
        "ATRP_INVALID_OR_DECREASING_TIME": _(
            "Axis AUTOTUNE records contain invalid or backward times; observations cannot be assigned to sessions."
        ),
        "ATRP_INVALID_AXIS": _("AUTOTUNE records include an invalid axis; session record counts are unavailable."),
        "SELECTION_AMBIGUOUS": _("Axis selection messages are invalid or conflicting; selected axes are uncertain."),
        "ATRP_BOUNDARY_ORDER_AMBIGUOUS": _(
            "AUTOTUNE records at session boundaries cannot be assigned because message order is unavailable."
        ),
    }
    codes = (
        [code for code in evidence.issues if code == "ATRP_REQUIRED_FIELDS_UNAVAILABLE"]
        if no_observations
        else [*evidence.qualifications, *evidence.issues]
    )
    findings = list(dict.fromkeys(messages[code] for code in codes if code in messages))
    boundaries = {session.start.time_s for session in evidence.sessions}
    boundaries.update(session.end.time_s for session in evidence.sessions if session.end is not None)
    unexplained = any(
        not (
            (event.source == "ATRP" and event.axis is None and "ATRP_INVALID_AXIS" in evidence.issues)
            or (event.source == "ATRP" and event.time_s in boundaries and "ATRP_BOUNDARY_ORDER_AMBIGUOUS" in evidence.issues)
            or f"{event.source}_INVALID_OR_DECREASING_TIME" in evidence.issues
        )
        for event in evidence.unassigned
    )
    if unexplained:
        findings.append(_("Some AUTOTUNE observations lack reliable session boundaries."))
    return findings


def _availability(
    log_data: "LogData", *, check_applicability: bool = True
) -> tuple[LogAvailabilityResult, PlaneAutotuneEvidence | None]:
    """Own report policy; direct analysis retains detector-based rejection reasons."""
    reason = None
    version = log_data.firmware_version
    if check_applicability:
        if log_data.vehicle_type is not None and log_data.vehicle_type != "ArduPlane":
            reason = _("Plane AUTOTUNE Analysis does not apply to this vehicle.")
        elif log_data.vehicle_type == "ArduPlane" and version is not None and version[:2] != (4, 7):
            reason = _("Plane AUTOTUNE Analysis currently supports ArduPlane 4.7.x only.")
    if reason is not None:
        return LogAvailabilityResult(
            available=False, state=LogAvailabilityState.INFO, reason=reason, issues=[], name=_("Plane AUTOTUNE Analysis")
        ), None
    evidence = PlaneAutotuneDetector.detect(log_data)
    records_present = log_data.msg_count.get("ATRP", 0) > 0
    no_tuning_observed = (
        evidence.firmware_supported
        and evidence.message_state is EvidenceState.VALID
        and evidence.activity_state is not EvidenceState.INVALID
        and not records_present
        and not evidence.sessions
        and not evidence.unassigned
    )
    messages = _diagnostics(evidence, no_observations=no_tuning_observed)
    usable = evidence.firmware_supported and (
        evidence.message_state is EvidenceState.VALID
        or evidence.activity_state is EvidenceState.VALID
        or bool(evidence.unassigned)
    )
    if not evidence.firmware_supported:
        reason = _("Plane AUTOTUNE interpretation is unavailable for this firmware identity.")
    elif not usable:
        reason = _("No usable AUTOTUNE evidence is available.")
    elif messages and not no_tuning_observed:
        reason = _("Partial AUTOTUNE evidence is available; review its limitations.")
    elif not evidence.sessions and not evidence.unassigned:
        reason = _("No AUTOTUNE records or session evidence observed in this log.")
    else:
        reason = (
            _("AUTOTUNE session and axis records available.")
            if records_present
            else _("AUTOTUNE session evidence available; no axis records observed.")
        )
    return LogAvailabilityResult(
        available=usable,
        state=LogAvailabilityState.WARNING
        if not usable or (messages and not no_tuning_observed)
        else LogAvailabilityState.INFO,
        reason=reason,
        issues=[] if no_tuning_observed else [AvailabilityIssue(message) for message in messages],
        name=_("Plane AUTOTUNE Analysis"),
    ), evidence


def _event_message(event: PlaneAutotuneEvent) -> str:
    if event.kind == "start":
        return _("AUTOTUNE started.")
    if event.kind == "stop":
        return _("AUTOTUNE stopped.")
    if event.kind == "finished" and event.axis is not None:
        return _("{axis} completion milestone observed.").format(axis=_axis_name(event.axis))
    return _("Axis selection observation.")


def _session_outcomes(session: PlaneAutotuneSession) -> list[LogAnalysis]:
    group = _("Session {number}").format(number=session.number)
    outcomes = [
        LogAnalysis(
            message=_event_message(event),
            timestamp_us=round(event.time_s * 1_000_000),
            severity="informational",
            source="MSG",
            group=group,
        )
        for event in session.events
        if event.kind in ("start", "stop", "finished")
    ]
    if session.termination is SessionTermination.RESTARTED and session.end is not None:
        outcomes.append(
            LogAnalysis(
                message=_("Another AUTOTUNE start ended this session."),
                timestamp_us=round(session.end.time_s * 1_000_000),
                severity="informational",
                source="MSG",
                group=group,
            )
        )
    if session.termination is SessionTermination.STOP_NOT_OBSERVED:
        outcomes.append(
            LogAnalysis(
                message=_("AUTOTUNE stop was not observed before the available evidence ended."),
                severity="warning",
                group=group,
            )
        )
    for axis, data in session.axes.items():
        selected = session.selected_axes is not None and axis in session.selected_axes
        message = None
        if data.activity_count is None and (selected or data.milestones or session.selected_axes is None):
            message = _("{axis} AUTOTUNE records are unavailable.").format(axis=_axis_name(axis))
        elif data.activity_count == 0 and selected:
            message = _("{axis} selected; no AUTOTUNE records assigned to this session.").format(axis=_axis_name(axis))
        elif data.activity_count and not data.milestones:
            message = _("{axis} AUTOTUNE records observed; completion not confirmed.").format(axis=_axis_name(axis))
        if message:
            outcomes.append(LogAnalysis(message=message, severity="informational", group=group))
    return outcomes


class PlaneAutotuneAvailabilityModel(BaseLogAvailabilityModel):
    """Check independent evidence without requiring mode, GPS, or ATRP records."""

    def check(self) -> LogAvailabilityResult:
        """Distinguish usable, partial and unsupported evidence."""
        availability, _evidence = _availability(self.log_data)
        return availability


class PlaneAutotuneAnalysis(BaseLogAnalysisModel):
    """Flatten detector facts into AMC's existing single-level grouped report."""

    def analyse(self) -> LogAnalysisResult:
        """Report observations without recommendations, writes or tune-quality verdicts."""
        availability, evidence = _availability(self.log_data, check_applicability=False)
        if not availability.available or evidence is None:
            return LogAnalysisResult(available=False, outcomes=[], name=availability.name, reason=availability.reason)
        if evidence.sessions:
            reason = (
                _("1 AUTOTUNE session identified.")
                if len(evidence.sessions) == 1
                else _("{count} AUTOTUNE sessions identified.").format(count=len(evidence.sessions))
            )
        elif evidence.unassigned:
            reason = _(
                "AUTOTUNE observations found, but no session boundaries could be established. "
                "The AUTOTUNE start event may have occurred before logging began."
            )
        elif evidence.message_state is not EvidenceState.VALID:
            reason = _("AUTOTUNE session evidence could not be evaluated.")
        elif self.log_data.msg_count.get("ATRP", 0) > 0:
            reason = _("AUTOTUNE records are present but could not be interpreted.")
        else:
            reason = _("No AUTOTUNE records or session evidence observed in this log.")
        outcomes: list[LogAnalysis] = []
        for session in evidence.sessions:
            outcomes.extend(_session_outcomes(session))
        unassigned = [event for event in evidence.unassigned if event.source == "MSG"]
        outcomes.extend(
            LogAnalysis(
                message=_("Unassigned observation: {observation}").format(observation=_event_message(event)),
                timestamp_us=round(event.time_s * 1_000_000),
                severity="informational",
                source="MSG",
                group=_("Unassigned evidence"),
            )
            for event in unassigned
        )
        outcomes.extend(
            LogAnalysis(
                message=_("{axis} AUTOTUNE records observed without reliable session assignment.").format(
                    axis=_axis_name(axis)
                ),
                severity="informational",
                source="ATRP",
                group=_("Unassigned evidence"),
            )
            for axis in PlaneAutotuneAxis
            if any(event.source == "ATRP" and event.axis is axis for event in evidence.unassigned)
        )
        availability_messages = {issue.message for issue in availability.issues}
        outcomes.extend(
            LogAnalysis(
                message=message,
                severity="informational",
                group=_("Evidence limits"),
            )
            for message in _diagnostics(
                evidence,
                no_observations=availability.state is LogAvailabilityState.INFO
                and not evidence.sessions
                and not evidence.unassigned,
            )
            if message not in availability_messages
        )
        outcomes.append(
            LogAnalysis(
                message=_("Completion milestones do not establish tuning quality or persistent gain storage."),
                severity="informational",
                group=_("Evidence limits"),
            )
        )
        return LogAnalysisResult(available=True, outcomes=outcomes, name=availability.name, reason=reason)
