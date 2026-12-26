"""
Rate-loop control quality analysis for ArduPilot flight logs.

This is a Phase 1 pilot: it grades the rate-controller output RMS of each
axis against the METHODIC-PID acceptable and oscillation boundaries. It
does not assess D-term noise or suggest parameter changes yet.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2026 L-X-Yao <46416489+L-X-Yao@users.noreply.github.com>

SPDX-License-Identifier: GPL-3.0-or-later
"""

from __future__ import annotations

from typing import Literal

import numpy as np

from ardupilot_methodic_configurator import _
from ardupilot_methodic_configurator.log_analysis.data_model_availability_base import (
    AvailabilityIssue,
    BaseLogAnalysisModel,
    BaseLogAvailabilityModel,
)
from ardupilot_methodic_configurator.log_analysis.data_model_log_analysis_result import (
    LogAnalysis,
    LogAnalysisResult,
)
from ardupilot_methodic_configurator.log_analysis.data_model_log_availability import (
    LogAvailabilityResult,
    LogAvailabilityState,
)

_RATE_FIELDS = ("TimeUS", "ROut", "POut", "YOut", "RDes", "PDes", "YDes")
_AXES = (
    ("Roll", "ROut", "RDes"),
    ("Pitch", "POut", "PDes"),
    ("Yaw", "YOut", "YDes"),
)

# METHODIC-PID's acceptable and oscillation boundaries for rate output RMS.
_RATE_OUT_WARN = 0.10
_RATE_OUT_CRIT = 0.15
_MIN_SAMPLES = 10  # ArduScope requires more than 10 usable samples

# Copter land-detector event ids in AP_Logger.h. 17 is the possible
# touchdown that precedes the confirmed 18.
_EV_LAND_COMPLETE_MAYBE = 17
_EV_LAND_COMPLETE = 18
_EV_NOT_LANDED = 28
_EV_FLIGHT_END = (_EV_LAND_COMPLETE_MAYBE, _EV_LAND_COMPLETE)
# The init and disarm land-flag setters write LAND_COMPLETE and then
# LAND_COMPLETE_MAYBE back to back, so only a 17 that close to the 18 proves
# the earlier candidate had been cleared; 1 s is a scheduling-stall margin.
_EV_CONFIRM_PAIR_SEC = 1.0


def _axis_label(axis: str) -> str:
    """Translate the axis name at call time so the active GUI language is used."""
    return {"Roll": _("Roll"), "Pitch": _("Pitch"), "Yaw": _("Yaw")}[axis]


def _flight_windows(marks: list[tuple[float, int]], start: float) -> list[tuple[float, float]]:
    """
    Group land-detector marks into in-flight windows.

    NOT_LANDED starts a flight, and every later NOT_LANDED ends the previous
    segment even if its LAND_COMPLETE was lost. LAND_COMPLETE ends the flight
    at the last LAND_COMPLETE_MAYBE before it, unless a LAND_COMPLETE_MAYBE
    follows it back to back: the land-flag setters log both events together,
    so the trailing event proves the earlier candidate had been cleared and
    the flight ran to the LAND_COMPLETE. An unconfirmed candidate leaves the
    window open; an open window is returned with an infinite end.
    """
    windows: list[tuple[float, float]] = []
    flying = marks[0][1] in _EV_FLIGHT_END
    touchdown: float | None = None
    for index, (when, event_id) in enumerate(marks):
        if event_id == _EV_NOT_LANDED:
            if flying:
                windows.append((start, touchdown if touchdown is not None else when))
            start = when
            flying = True
            touchdown = None
        elif event_id == _EV_LAND_COMPLETE:
            if flying:
                cleared = (
                    index + 1 < len(marks)
                    and marks[index + 1][1] == _EV_LAND_COMPLETE_MAYBE
                    and marks[index + 1][0] - when <= _EV_CONFIRM_PAIR_SEC
                )
                windows.append((start, when if cleared else (touchdown if touchdown is not None else when)))
            flying = False
            touchdown = None
        elif flying:
            touchdown = when
    if flying:
        windows.append((start, float("inf")))
    return windows


class RateLoopLogAvailabilityModel(BaseLogAvailabilityModel):
    """Checks that the RATE message carries the fields the analysis needs."""

    def check(self) -> LogAvailabilityResult:
        records = self.log_data.get_message_columns("RATE")
        if records is None or len(records) == 0:
            return LogAvailabilityResult(
                available=False,
                state=LogAvailabilityState.WARNING,
                reason=_("RATE messages not found, the rate-loop check needs them"),
                issues=[AvailabilityIssue(_("No RATE messages found"))],
                name=_("Rate Loop"),
            )

        issues = self.check_fields_present("RATE", _RATE_FIELDS)
        step, name = self.resolve_message_step("RATE", _("Rate Loop"))
        return self.build_result(issues, name, related_step=step)


class RateLoopLogAnalysis(BaseLogAnalysisModel):
    """Grades rate-controller output RMS per axis against METHODIC-PID limits."""

    def analyse(self) -> LogAnalysisResult:
        records = self.log_data.get_message_columns("RATE")
        if records is None or len(records) == 0:
            return LogAnalysisResult(
                available=False,
                outcomes=[],
                name=_("Rate Loop Analysis"),
                reason=_("No RATE data available for analysis"),
            )

        time_seconds, time_issues = self.field_values_or_issue(
            "RATE",
            "TimeUS",
            missing_field_message=_("TimeUS field not present in this firmware's RATE schema"),
            missing_values_message=_("TimeUS missing from RATE records"),
        )
        if time_seconds is None:
            return LogAnalysisResult(
                available=False,
                outcomes=[],
                name=_("Rate Loop Analysis"),
                reason=time_issues[0].message if time_issues else _("RATE time data unavailable"),
            )

        mask, armed_note, empty_reason = self._analysis_mask(time_seconds)
        if not mask.any():
            return LogAnalysisResult(
                available=False,
                outcomes=[],
                name=_("Rate Loop Analysis"),
                reason=empty_reason,
            )

        outcomes, analysed_axes, skipped_axes = self._collect_outcomes(time_seconds, mask)
        if analysed_axes == 0:
            return LogAnalysisResult(
                available=False,
                outcomes=[],
                name=_("Rate Loop Analysis"),
                reason=_("RATE data present but too few usable samples"),
            )

        reason = self._completion_reason(outcomes, analysed_axes, skipped_axes, armed_note)
        step, _name = self.resolve_message_step("RATE", _("Rate Loop"))
        return LogAnalysisResult(
            available=True,
            outcomes=outcomes,
            name=_("Rate Loop Analysis"),
            reason=reason,
            related_step=step,
        )

    def _collect_outcomes(self, time_seconds: np.ndarray, mask: np.ndarray) -> tuple[list[LogAnalysis], int, list[str]]:
        """Analyse every axis and return outcomes, the analysed count and skipped axes."""
        outcomes: list[LogAnalysis] = []
        analysed_axes = 0
        skipped_axes: list[str] = []
        for axis, out_field, des_field in _AXES:
            outcome = self._analyse_axis(axis, out_field, des_field, time_seconds, mask)
            if outcome is None:
                skipped_axes.append(axis)
                continue
            analysed_axes += 1
            if outcome.severity is not None:
                outcomes.append(outcome)
        return outcomes, analysed_axes, skipped_axes

    @staticmethod
    def _completion_reason(outcomes: list[LogAnalysis], analysed_axes: int, skipped_axes: list[str], armed_note: str) -> str:
        """Build the completion reason, naming any axes that could not be analysed."""
        if skipped_axes:
            if outcomes:
                reason = _("Rate loop analysis complete for {n} of {total} axes; not analysed: {skipped}").format(
                    n=analysed_axes, total=len(_AXES), skipped=", ".join(_axis_label(axis) for axis in skipped_axes)
                )
            else:
                reason = _(
                    "Rate loop analysis complete for {n} of {total} axes; all analysed axes are "
                    "within the acceptable boundary; not analysed: {skipped}"
                ).format(
                    n=analysed_axes,
                    total=len(_AXES),
                    skipped=", ".join(_axis_label(axis) for axis in skipped_axes),
                )
        elif outcomes:
            reason = _("Rate loop analysis complete")
        else:
            reason = _("Rate loop analysis complete; all axes are within the acceptable boundary")
        if armed_note:
            reason = f"{reason}; {armed_note}"
        return reason

    def _analysis_mask(self, time_seconds: np.ndarray) -> tuple[np.ndarray, str, str]:
        """Return the sample mask, its scope note, and the reason to use when it is empty."""
        armed = self._armed_mask(time_seconds)
        flight = self._flight_mask(time_seconds)
        arm_records = self.log_data.get_message_columns("ARM")
        arm_unverified = (
            arm_records is not None and len(arm_records) > 0 and not self.timestamp_scaling_verified("ARM", "TimeUS")
        )
        ev_records = self.log_data.get_message_columns("EV")
        ev_unverified = ev_records is not None and len(ev_records) > 0 and not self.timestamp_scaling_verified("EV", "TimeUS")
        if armed is None:
            if flight is None:
                if arm_unverified or ev_unverified:
                    missing = ", ".join(
                        field
                        for field, unverified in (("ARM.TimeUS", arm_unverified), ("EV.TimeUS", ev_unverified))
                        if unverified
                    )
                    note = _("Missing FMTU timestamp-scaling metadata for {fields}; all RATE samples were used").format(
                        fields=missing
                    )
                else:
                    note = _("No ARM message; all RATE samples were used")
                return np.ones(len(time_seconds), dtype=bool), note, _("No RATE samples in flight")
            note = (
                _("Missing FMTU timestamp-scaling metadata for ARM.TimeUS; in-flight samples were used")
                if arm_unverified
                else _("No ARM message; in-flight samples were used")
            )
            return flight, note, _("No RATE samples in flight")
        if flight is None:
            note = (
                _("Missing FMTU timestamp-scaling metadata for EV.TimeUS; all armed RATE samples were used")
                if ev_unverified
                else _("No in-flight evidence; all armed RATE samples were used")
            )
            return armed, note, _("ARM data present but no armed RATE samples")
        return armed & flight, "", _("ARM data present but no armed in-flight RATE samples")

    def _flight_mask(self, time_seconds: np.ndarray) -> np.ndarray | None:
        """Return the in-flight RATE window, or None when the log has no land-detector marks."""
        if (
            not self.field_available("EV", "Id")
            or not self.field_available("EV", "TimeUS")
            or not self.timestamp_scaling_verified("EV", "TimeUS")
        ):
            return None
        event_ids = self.log_data.get_field("EV", "Id")
        event_times = self.log_data.get_field("EV", "TimeUS")
        marks = sorted(
            (float(when), int(event_id))
            for when, event_id in zip(event_times, event_ids, strict=True)
            if event_id in (_EV_NOT_LANDED, *_EV_FLIGHT_END)
        )
        if not marks:
            return None

        start = float(time_seconds[0]) if len(time_seconds) else 0.0
        mask = np.zeros(len(time_seconds), dtype=bool)
        for begin, end in _flight_windows(marks, start):
            mask |= (time_seconds >= begin) & (time_seconds < end)
        return mask

    def _armed_mask(self, time_seconds: np.ndarray) -> np.ndarray | None:
        """
        Return RATE samples inside arm/disarm windows, or None when the log has no ARM.

        This is deliberately not the inherited _armed_time_windows(): an open
        final window ends with the last RATE sample, not the last ARM event
        (which is often the arm event itself). A log whose first ARM event is
        a disarm starts armed, matching the inference used by the attitude
        saturation model.
        """
        arm = self.log_data.get_message_columns("ARM")
        if arm is None or len(arm) == 0 or not self.timestamp_scaling_verified("ARM", "TimeUS"):
            return None
        names = tuple(arm.dtype.names or ())
        mask = np.zeros(len(time_seconds), dtype=bool)
        if "ArmState" not in names or "TimeUS" not in names:
            return mask

        states = self.log_data.get_field("ARM", "ArmState")
        arm_times = self.log_data.get_field("ARM", "TimeUS")
        start: float | None = None
        if len(states) and not states[0] and len(time_seconds) and float(arm_times[0]) > float(time_seconds[0]):
            start = float(time_seconds[0])
        for state, timestamp in zip(states, arm_times, strict=True):
            if state and start is None:
                start = float(timestamp)
            elif not state and start is not None:
                mask |= (time_seconds >= start) & (time_seconds <= float(timestamp))
                start = None
        if start is not None:
            end = float(time_seconds[-1]) if len(time_seconds) else start
            mask |= (time_seconds >= start) & (time_seconds <= end)
        return mask

    def _analyse_axis(
        self,
        axis: str,
        out_field: str,
        des_field: str,
        time_seconds: np.ndarray,
        mask: np.ndarray,
    ) -> LogAnalysis | None:
        if not self.field_available("RATE", out_field) or not self.field_available("RATE", des_field):
            return None

        out_values = self.log_data.get_field("RATE", out_field)
        des_values = self.log_data.get_field("RATE", des_field)
        valid = mask & np.isfinite(out_values) & np.isfinite(des_values)
        if np.count_nonzero(valid) <= _MIN_SAMPLES:
            return None
        return self._axis_outcome(axis, out_values, time_seconds, valid)

    def _axis_outcome(
        self,
        axis: str,
        out_values: np.ndarray,
        time_seconds: np.ndarray,
        valid: np.ndarray,
    ) -> LogAnalysis:
        """Grade one axis that has enough usable samples."""
        out_used = np.abs(out_values[valid])
        rms = float(np.sqrt(np.mean(out_used**2)))
        if rms < _RATE_OUT_WARN:
            return LogAnalysis(
                message=_("{axis} rate output RMS is {rms:.3f}, within the {limit:.2f} acceptable boundary").format(
                    axis=_axis_label(axis), rms=rms, limit=_RATE_OUT_WARN
                ),
                value=rms,
            )

        peak_index = int(np.argmax(out_used))
        peak_value = float(out_used[peak_index])
        peak_time_us = float(time_seconds[valid][peak_index] * 1e6)
        severity: Literal["warning", "critical"] = "critical" if rms >= _RATE_OUT_CRIT else "warning"
        if severity == "critical":
            message = _(
                "{axis} rate output RMS is {rms:.3f} (critical, METHODIC-PID oscillation boundary "
                "{limit:.2f}); peak {peak:.3f}"
            ).format(axis=_axis_label(axis), rms=rms, limit=_RATE_OUT_CRIT, peak=peak_value)
        else:
            message = _(
                "{axis} rate output RMS is {rms:.3f} (warning, METHODIC-PID acceptable boundary {limit:.2f}); peak {peak:.3f}"
            ).format(axis=_axis_label(axis), rms=rms, limit=_RATE_OUT_WARN, peak=peak_value)
        return LogAnalysis(
            message=message,
            timestamp_us=peak_time_us,
            value=rms,
            severity=severity,
            source="METHODIC-PID",
        )


__all__ = ["RateLoopLogAnalysis", "RateLoopLogAvailabilityModel"]
