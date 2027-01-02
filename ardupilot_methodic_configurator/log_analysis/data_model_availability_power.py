"""
Board power (POWR) availability and analysis models.

ArduPilot writes POWR in AP_Logger::Write_Power() on ChibiOS autopilots only,
from the battery monitor update (10 Hz on Copter), when the LOG_BITMASK
"Battery Monitor" bit is set. Since ArduPilot 4.4 Vcc and VServo are NaN when
the board does not measure that rail; older firmware logs 0 for them. Bit 2 of
the Safety field is set while the vehicle is armed.

Before arming, AP_Arming::board_voltage_checks() rejects a board voltage
below BRD_VBUS_MIN or above a fixed 5.8 V, and a servo rail voltage below
BRD_VSERVO_MIN (both minimums from AP_BoardConfig). The analysis compares each
armed sample with the value the two configurable minimums had at that time in
the log, and never with a limit of its own.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2026 Arcco Chakraborty <f20250719@pilani.bits-pilani.ac.in>

SPDX-License-Identifier: GPL-3.0-or-later
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import TYPE_CHECKING

import numpy as np

from ardupilot_methodic_configurator import _
from ardupilot_methodic_configurator.log_analysis.data_model_availability_base import (
    AvailabilityIssue,
    BaseLogAnalysisModel,
    BaseLogAvailabilityModel,
    BaseLogModel,
)
from ardupilot_methodic_configurator.log_analysis.data_model_log_analysis_result import LogAnalysis, LogAnalysisResult
from ardupilot_methodic_configurator.log_analysis.data_model_log_availability import (
    LogAvailabilityResult,
    LogAvailabilityState,
)

if TYPE_CHECKING:
    from ardupilot_methodic_configurator.log_analysis.data_model_log_analysis_context import LogAnalysisContext
    from ardupilot_methodic_configurator.log_analysis.data_model_log_data import LogData

_POWR = "POWR"

# Write_Power() sets bit 2 of the Safety field while the vehicle is soft-armed
_SAFETY_ARMED = 4


@dataclass(frozen=True)
class _Dips:
    """Samples of one rail below the minimum in force at their time."""

    lowest: float
    limit: float
    first_time: float
    last_time: float
    intervals: int
    samples: int


@dataclass(frozen=True)
class _ArmedTime:
    """The armed POWR samples, the armed period each belongs to, and the ARM windows when the log has them."""

    mask: np.ndarray
    periods: np.ndarray  # index of the armed period of each sample, -1 while disarmed
    windows: tuple[tuple[float, float], ...] | None  # None when armed time comes from the POWR Safety field

    @classmethod
    def from_windows(cls, time_seconds: np.ndarray, windows: list[tuple[float, float]]) -> _ArmedTime:
        periods = np.full(len(time_seconds), -1)
        for index, (start, end) in enumerate(windows):
            periods[(time_seconds >= start) & (time_seconds <= end)] = index
        return cls(periods >= 0, periods, tuple(windows))

    @classmethod
    def from_mask(cls, mask: np.ndarray) -> _ArmedTime:
        starts = mask & ~np.concatenate(([False], mask[:-1]))
        return cls(mask, np.where(mask, np.cumsum(starts) - 1, -1), None)

    def armed_at(self, time_s: float) -> bool | None:
        """Return whether the ARM windows show the vehicle armed at time_s, or None without ARM data."""
        if self.windows is None:
            return None
        return any(start <= time_s <= end for start, end in self.windows)


def _find_dips(
    time_seconds: np.ndarray, values: np.ndarray, usable: np.ndarray, limits: np.ndarray, periods: np.ndarray
) -> _Dips | None:
    """
    Group the usable samples below an enabled minimum (above 0) into runs of consecutive samples.

    A run also ends where the armed period changes, because the log may have no POWR row between two flights.
    """
    below = usable & (limits > 0) & (np.where(usable, values, np.inf) < limits)
    indices = np.flatnonzero(below)
    if len(indices) == 0:
        return None
    lowest_index = indices[np.argmin(values[indices])]
    return _Dips(
        lowest=float(values[lowest_index]),
        limit=float(limits[lowest_index]),
        first_time=float(time_seconds[indices[0]]),
        last_time=float(time_seconds[indices[-1]]),
        intervals=1 + int(np.count_nonzero((np.diff(indices) > 1) | (np.diff(periods[indices]) != 0))),
        samples=len(indices),
    )


def _limit_change_message(armed_at_change: bool | None) -> str:
    """Word a minimum's change by whether the vehicle was armed when it was made; None means unknown."""
    if armed_at_change is None:
        return _(
            "{name} changed during the log, from {before:g} to {after:g}; "
            "comparisons used the value in force at the time of each reading"
        )
    if armed_at_change:
        return _(
            "{name} changed while armed, from {before:g} to {after:g}; "
            "comparisons used the value in force at the time of each reading"
        )
    return _(
        "{name} changed between armed periods, from {before:g} to {after:g}; "
        "comparisons used the value in force at the time of each reading"
    )


def _lowest(time_seconds: np.ndarray, values: np.ndarray, usable: np.ndarray) -> tuple[float, float]:
    """Return the lowest usable value and its time in seconds."""
    indices = np.flatnonzero(usable)
    lowest_index = indices[np.argmin(values[indices])]
    return float(values[lowest_index]), float(time_seconds[lowest_index])


class _PowerStepMixin(BaseLogModel):
    """Resolve the configuration step for POWR findings."""

    def resolve_message_step(self, message_name: str, fallback_name: str) -> tuple[str, str]:
        """
        Fall back to the Battery Monitor step when the POWR lookup finds no single step.

        Some vehicles' configuration steps document POWR in both the Battery Monitor
        and the notch filter steps, which makes the message lookup ambiguous. POWR is
        logged under the "Battery Monitor" LOG_BITMASK bit, so use the step that sets
        BATT_MONITOR.
        """
        step, name = super().resolve_message_step(message_name, fallback_name)
        if not step and message_name == _POWR:
            step = self.step_for_parameter("BATT_MONITOR")
        return step, name


class PowerLogAvailabilityModel(_PowerStepMixin, BaseLogAvailabilityModel):
    """
    Checks presence and readability of board power (POWR) data.

    Gated by the LOG_BITMASK "Battery Monitor" bit, the same bit as BAT.
    """

    def check(self) -> LogAvailabilityResult:
        records = self.log_data.get_message_columns(_POWR)
        if records is None or len(records) == 0:
            return self._diagnose_absence()

        issues = self.check_fields_present(_POWR, ("TimeUS",))
        issues += self.check_voltage_fields()
        step, name = self.resolve_message_step(_POWR, _("Power monitor"))
        return self.build_result(issues, name, related_step=step)

    def _diagnose_absence(self) -> LogAvailabilityResult:
        """Diagnose why POWR data is absent using LOG_BITMASK."""
        step, name = self.resolve_message_step(_POWR, _("Power monitor"))
        reason, issues, _bitmask_disabled = self.diagnose_bitmask_absence(
            _POWR,
            "Battery Monitor",
            _("Power monitor"),
            not_logged_hint=_("only ChibiOS autopilots write POWR, SITL and Linux boards never log it"),
        )
        return LogAvailabilityResult(
            available=False, state=LogAvailabilityState.WARNING, reason=reason, issues=issues, name=name, related_step=step
        )

    def check_voltage_fields(self) -> list[AvailabilityIssue]:
        """
        Check that the Vcc and VServo fields exist.

        Their values are not checked: NaN means the board does not measure that rail.
        """
        return [
            AvailabilityIssue(
                _("{field} field not present in this firmware's {msg} schema").format(field=field_name, msg=_POWR)
            )
            for field_name in ("Vcc", "VServo")
            if not self.field_available(_POWR, field_name)
        ]


class PowerLogAnalysis(_PowerStepMixin, BaseLogAnalysisModel):
    """Checks board and servo rail voltages while armed."""

    def __init__(self, log_data: LogData, context: LogAnalysisContext) -> None:
        super().__init__(log_data, context)
        self._parameter_history = context.parameter_history
        if not (self._parameter_history.initial_values or self._parameter_history.changes) and log_data.parameter_history:
            self._parameter_history = log_data.parameter_history

    def analyse(self) -> LogAnalysisResult:
        step, availability_name = self.resolve_message_step(_POWR, _("Power monitor"))
        # the GUI pairs an analysis with its availability check by "<availability name> Analysis"
        name = _("{name} Analysis").format(name=availability_name)
        records = self.log_data.get_message_columns(_POWR)
        if records is None or len(records) == 0:
            return LogAnalysisResult(available=False, outcomes=[], name=name, reason=_("No POWR data available for analysis"))

        time_seconds, time_issues = self.field_values_or_issue(
            _POWR,
            "TimeUS",
            missing_field_message=_("TimeUS field not present in this firmware's POWR schema"),
            missing_values_message=_("TimeUS missing from POWR records"),
        )
        if time_seconds is None:
            return LogAnalysisResult(available=False, outcomes=[], name=name, reason=time_issues[0].message)

        windows = self._armed_windows(time_seconds)
        armed_note = ""
        arm_records = self.log_data.get_message_columns("ARM")
        arm_missing_scaling = (
            arm_records is not None and len(arm_records) > 0 and not self.timestamp_scaling_verified("ARM", "TimeUS")
        )
        if windows is not None:
            armed = _ArmedTime.from_windows(time_seconds, windows)
        else:
            safety_mask = self._safety_armed_mask()
            if safety_mask is None:
                reason = (
                    _(
                        "Missing FMTU timestamp-scaling metadata for ARM.TimeUS and no POWR Safety field, "
                        "so the armed time is unknown"
                    )
                    if arm_missing_scaling
                    else _("No ARM message and no POWR Safety field, so the armed time is unknown")
                )
                return LogAnalysisResult(available=False, outcomes=[], name=name, reason=reason)
            armed = _ArmedTime.from_mask(safety_mask)
            armed_note = (
                _("Missing FMTU timestamp-scaling metadata for ARM.TimeUS; armed time taken from the POWR Safety field")
                if arm_missing_scaling
                else _("No ARM message; armed time taken from the POWR Safety field")
            )
        if not armed.mask.any():
            return LogAnalysisResult(available=False, outcomes=[], name=name, reason=_("No armed POWR samples"))

        outcomes = self.check_board_voltage(time_seconds, armed, step)
        outcomes += self.check_servo_rail_voltage(time_seconds, armed, step)

        reason = _("Board power analysis complete")
        if armed_note:
            reason = f"{reason}; {armed_note}"
        return LogAnalysisResult(available=True, outcomes=outcomes, name=name, reason=reason, related_step=step)

    def _armed_windows(self, time_seconds: np.ndarray) -> list[tuple[float, float]] | None:
        """
        Return the armed time windows in seconds, or None when the log has no ARM message.

        Builds on _armed_time_windows() with the two corrections RateLoopLogAnalysis also makes:
        a log whose first ARM row is a disarm started armed, and a window still open at the last
        ARM row runs to the last POWR sample. A brownout ends the log while armed, so without the
        second correction its voltage dip would fall outside armed time.
        """
        arm = self.log_data.get_message_columns("ARM")
        if arm is None or len(arm) == 0 or not self.timestamp_scaling_verified("ARM", "TimeUS"):
            return None
        names = tuple(arm.dtype.names or ())
        if "ArmState" not in names or "TimeUS" not in names or len(time_seconds) == 0:
            return []

        states = self.log_data.get_field("ARM", "ArmState")
        arm_times = self.log_data.get_field("ARM", "TimeUS")
        windows = self._armed_time_windows()
        if not states[0] and float(arm_times[0]) > float(time_seconds[0]):
            windows.insert(0, (float(time_seconds[0]), float(arm_times[0])))
        if states[-1] and windows:
            start, end = windows[-1]
            windows[-1] = (start, max(end, float(time_seconds[-1])))
        return windows

    def _safety_armed_mask(self) -> np.ndarray | None:
        """Return the samples whose Safety field has the armed bit set, or None when the field is absent."""
        safety = self._float_field("Safety")
        if safety is None:
            return None
        valid = np.isfinite(safety)
        armed: np.ndarray = valid & ((np.where(valid, safety, 0).astype(np.int64) & _SAFETY_ARMED) != 0)
        return armed

    def _float_field(self, field_name: str) -> np.ndarray | None:
        if not self.field_available(_POWR, field_name):
            return None
        return np.asarray(self.log_data.get_field(_POWR, field_name), dtype=float)

    def _limits_at(self, name: str, time_seconds: np.ndarray) -> np.ndarray | None:
        """
        Return the value a parameter had at each sample's time, or None when the log does not contain it.

        Uses the log's parameter history, so a minimum changed during the log applies only from that change on.
        Samples for which no value is known are NaN.
        """
        history = self._parameter_history
        if name in history.initial_values or name in history.changes:
            values = [history.value_at(name, float(time_s)) for time_s in time_seconds]
            limits = np.array([np.nan if value is None else value for value in values], dtype=float)
        elif name in self.parameters:
            limits = np.full(len(time_seconds), float(self.parameters[name]))
        else:
            return None
        return np.where(np.isfinite(limits), limits, np.nan)

    def check_board_voltage(self, time_seconds: np.ndarray, armed: _ArmedTime, step: str) -> list[LogAnalysis]:
        """Report the armed Vcc minimum, or its dips below the BRD_VBUS_MIN in force at their time."""
        vcc = self._float_field("Vcc")
        if vcc is None:
            return []
        measured = np.isfinite(vcc) & (vcc != 0)
        if not measured.any():  # an autopilot cannot run at 0 V; firmware before 4.4 logs 0 when it does not measure Vcc
            return [
                LogAnalysis(
                    message=_("Board voltage (Vcc) is not measured on this autopilot"),
                    severity="informational",
                    related_step=step,
                )
            ]
        usable = armed.mask & np.isfinite(vcc)
        if not usable.any():
            return []

        limits = self._limits_at("BRD_VBUS_MIN", time_seconds)
        lowest = self._lowest_outcome(
            _("Lowest board voltage (Vcc) while armed: {lowest:.2f} V"), time_seconds, vcc, usable, step
        )
        if limits is None:
            note = _("BRD_VBUS_MIN is not in this log, so board voltage was not compared with an arming minimum")
            return [lowest, LogAnalysis(message=note, related_step=step, severity="informational")]

        lowest.param_name = "BRD_VBUS_MIN"
        notes = self._limit_change_outcomes("BRD_VBUS_MIN", time_seconds, limits, usable, armed, step)
        missing_limits = np.count_nonzero(usable & np.isnan(limits))
        if missing_limits:
            note = _(
                "Board voltage (Vcc) could not be compared with the arming minimum for {missing} of {total} armed readings "
                "because no BRD_VBUS_MIN value was known at those times"
            ).format(missing=missing_limits, total=np.count_nonzero(usable))
            notes.append(LogAnalysis(message=note, related_step=step, severity="informational"))

        dips = _find_dips(time_seconds, vcc, usable, limits, armed.periods)
        if dips is not None:
            message = _(
                "Board voltage (Vcc) fell below BRD_VBUS_MIN ({limit:.2f} V), the vehicle's configured arming "
                "minimum, while armed: lowest {lowest:.2f} V, in {intervals} interval(s) and {samples} sample(s)"
            ).format(limit=dips.limit, lowest=dips.lowest, intervals=dips.intervals, samples=dips.samples)
            return [self._dip_outcome(message, dips, "BRD_VBUS_MIN", step), *notes]

        return [lowest, *notes, *self._disabled_board_minimum_outcomes(limits, usable, step)]

    @staticmethod
    def _disabled_board_minimum_outcomes(limits: np.ndarray, usable: np.ndarray, step: str) -> list[LogAnalysis]:
        """Say so when BRD_VBUS_MIN disabled the board voltage minimum (0 or less) throughout armed time."""
        known = usable & np.isfinite(limits)
        if not known.any() or (limits[known] > 0).any():
            return []
        value = float(limits[known][-1])
        return [
            LogAnalysis(
                message=_(
                    "BRD_VBUS_MIN is {value:g}, which disables the board voltage arming minimum, "
                    "so Vcc was not compared with a minimum"
                ).format(value=value),
                value=value,
                param_name="BRD_VBUS_MIN",
                related_step=step,
                severity="informational",
            )
        ]

    def check_servo_rail_voltage(self, time_seconds: np.ndarray, armed: _ArmedTime, step: str) -> list[LogAnalysis]:
        """Report VServo against BRD_VSERVO_MIN, only while that arming check is enabled (above 0)."""
        limits = self._limits_at("BRD_VSERVO_MIN", time_seconds)
        vservo = self._float_field("VServo")
        if limits is None or vservo is None or not (armed.mask & (limits > 0)).any():
            return []
        if not np.isfinite(vservo).any():
            return [
                LogAnalysis(
                    message=_("Servo rail voltage (VServo) is not measured on this autopilot"),
                    param_name="BRD_VSERVO_MIN",
                    related_step=step,
                    severity="informational",
                )
            ]
        usable = armed.mask & np.isfinite(vservo)
        enabled = usable & (limits > 0)
        if not enabled.any():
            return []

        changes = self._limit_change_outcomes("BRD_VSERVO_MIN", time_seconds, limits, usable, armed, step)
        dips = _find_dips(time_seconds, vservo, enabled, limits, armed.periods)
        if dips is not None:
            message = _(
                "Servo rail voltage (VServo) fell below BRD_VSERVO_MIN ({limit:.2f} V), the vehicle's configured arming "
                "minimum, while armed: lowest {lowest:.2f} V, in {intervals} interval(s) and {samples} sample(s)"
            ).format(limit=dips.limit, lowest=dips.lowest, intervals=dips.intervals, samples=dips.samples)
            return [self._dip_outcome(message, dips, "BRD_VSERVO_MIN", step), *changes]

        lowest = self._lowest_outcome(
            _("Lowest servo rail voltage (VServo) while armed: {lowest:.2f} V"), time_seconds, vservo, enabled, step
        )
        lowest.param_name = "BRD_VSERVO_MIN"
        return [lowest, *changes]

    @staticmethod
    def _lowest_outcome(
        message: str, time_seconds: np.ndarray, values: np.ndarray, usable: np.ndarray, step: str
    ) -> LogAnalysis:
        lowest, lowest_time = _lowest(time_seconds, values, usable)
        return LogAnalysis(
            message=message.format(lowest=lowest),
            timestamp_us=lowest_time * 1e6,
            value=lowest,
            related_step=step,
            severity="informational",
        )

    def _limit_change_outcomes(  # pylint: disable=too-many-arguments,too-many-positional-arguments
        self, name: str, time_seconds: np.ndarray, limits: np.ndarray, usable: np.ndarray, armed: _ArmedTime, step: str
    ) -> list[LogAnalysis]:
        """
        Report each minimum change after the first analysed sample and through the last.

        The change is dated by its parameter record and called armed or between armed periods from the ARM windows.
        Without ARM data, the wording stays neutral.
        """
        edits = self._parameter_history.changes.get(name)
        if not edits:
            return []
        indices = np.flatnonzero(usable & np.isfinite(limits))
        if len(indices) < 2:
            return []
        sample_times = time_seconds[indices]
        first = indices[np.argmin(sample_times)]
        end = sample_times.max()
        before = float(limits[first])
        outcomes = []
        for edit in edits:
            if edit.time_s <= time_seconds[first]:
                continue
            if edit.time_s > end:
                break
            outcomes.append(
                LogAnalysis(
                    message=_limit_change_message(armed.armed_at(edit.time_s)).format(
                        name=name, before=before, after=edit.value
                    ),
                    timestamp_us=edit.time_s * 1e6,
                    value=edit.value,
                    param_name=name,
                    related_step=step,
                    severity="informational",
                )
            )
            before = edit.value
        return outcomes

    @staticmethod
    def _dip_outcome(message: str, dips: _Dips, param_name: str, step: str) -> LogAnalysis:
        return LogAnalysis(
            message=message,
            timestamp_us=dips.first_time * 1e6,
            end_timestamp_us=dips.last_time * 1e6,
            value=dips.lowest,
            param_name=param_name,
            related_step=step,
            severity="warning",
            evidence={param_name: dips.limit, "intervals": float(dips.intervals), "samples": float(dips.samples)},
        )
