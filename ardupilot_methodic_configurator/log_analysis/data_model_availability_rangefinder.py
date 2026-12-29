"""
Rangefinder (RFND) availability and analysis models.

RangeFinder::Log_RFND() writes one RFND row per rangefinder backend that ArduPilot allocated, so a configured
rangefinder that was never detected has no RFND rows. The rows are logged under a LOG_BITMASK bit that each vehicle
chooses: Control Tuning (CTUN) on Copter, Rangefinder on Plane and Rover.

Up to ArduPilot 4.6 RFND.Dist is a uint16 in centimetres with a fixed-point multiplier; from 4.7 it is a float in
metres. LogData returns metres for both. RFND.Stat is the RangeFinder::Status enum, and RFND.Quality is -1 when the
driver does not report a signal quality.

Before arming, RangeFinder::prearm_healthy() fails for NotConnected and NoData and accepts OutOfRangeLow,
OutOfRangeHigh and Good, so the analysis warns only about the first two. It accepts NoData from the NRA24_CAN and
HEXSOON_RADAR radars, which stop sending data without relative motion. The ground clearance parameter
(RNGFNDn_GNDCLEAR in cm up to 4.6, RNGFNDn_GNDCLR in m from 4.7) is the range a downward-facing rangefinder should
read on the ground; EKF3 uses it as the lowest range it accepts while on the ground.

This file is part of ArduPilot Methodic Configurator. https://github.com/ArduPilot/MethodicConfigurator

SPDX-FileCopyrightText: 2026 Sne-k

SPDX-License-Identifier: GPL-3.0-or-later
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np

from ardupilot_methodic_configurator import _
from ardupilot_methodic_configurator.log_analysis.data_model_availability_base import (
    BaseLogAnalysisModel,
    BaseLogAvailabilityModel,
    BaseLogModel,
)
from ardupilot_methodic_configurator.log_analysis.data_model_log_analysis_result import LogAnalysis, LogAnalysisResult
from ardupilot_methodic_configurator.log_analysis.data_model_log_availability import (
    AvailabilityIssue,
    LogAvailabilityResult,
    LogAvailabilityState,
)
from ardupilot_methodic_configurator.log_analysis.utils import RFND_STATUS_NAMES

_RFND = "RFND"
_POWR = "POWR"

# RFND.Stat values, see RFND_STATUS_NAMES
_STATUS_GOOD = 4
# RangeFinder::prearm_healthy() refuses to arm with these, so they are a fault when they happen while armed.
# It also refuses PoweredDown, but in flight that is the power saving above RNGFNDn_PWRRNG, not a fault.
_STATUS_NOT_CONNECTED = 0
_STATUS_NO_DATA = 1
# RNGFNDn_TYPE of NRA24_CAN and HEXSOON_RADAR, for which prearm_healthy() accepts NoData
_TYPES_WITH_NORMAL_NO_DATA = (39, 44)

_ROTATION_PITCH_270 = 25  # facing down; the only orientation the ground clearance applies to
_QUALITY_UNKNOWN = -1

# AP_Logger::Write_Power() sets bit 2 of the POWR Safety field while the vehicle is soft-armed
_SAFETY_ARMED = 4

# The parameter groups are RNGFND1_ to RNGFND9_ and RNGFNDA_ for the tenth rangefinder
_INSTANCE_LABELS = "123456789A"

# LOG_BITMASK bit names, as documented in apm.pdef.xml, that RangeFinder::set_log_rfnd_bit() gets on each vehicle.
# Rover logs name their firmware ArduRover; Rover is the name of the vehicle type in this application.
_RFND_LOG_BIT_NAMES: dict[str, str] = {
    "ArduCopter": "Control Tuning",
    "Heli": "Control Tuning",
    "ArduPlane": "Rangefinder",
    "ArduRover": "Rangefinder",
    "Rover": "Rangefinder",
}

# ArduPilot has no tolerance of its own for the ground clearance. This one is a judgement call, not a sensor
# specification, meant to report only a clearly wrong parameter.
_GROUND_CLEARANCE_TOLERANCE_M = 0.10

# Maximum multiple of the usual armed spacing treated as variable logging cadence rather than a log gap.
# Observed on real multi-rangefinder ArduPilot 4.5.6 logs where RFND intervals range from 0.05 s to 0.5 s.
_MAX_INTERVAL_GAP_FACTOR = 10.0


def _instance_label(instance: int) -> str:
    """Return the rangefinder number ArduPilot uses in its parameter names and messages, 1 to 9 then A."""
    return _INSTANCE_LABELS[instance] if 0 <= instance < len(_INSTANCE_LABELS) else str(instance + 1)


def _status_name(status: int) -> str:
    return RFND_STATUS_NAMES.get(status, str(status))


def _armed_sample_durations(times: np.ndarray, periods: np.ndarray, armed: np.ndarray) -> np.ndarray:
    """Return elapsed seconds attributed to each reading, excluding disarmed rows and capping large gaps."""
    durations = np.zeros(len(times), dtype=float)
    armed_indices = np.flatnonzero(armed)
    if len(armed_indices) < 2:
        return durations
    raw_diffs = np.diff(times[armed_indices])
    same_period = np.diff(periods[armed_indices]) == 0
    within_period_diffs = raw_diffs[same_period & (raw_diffs >= 0)]
    if len(within_period_diffs) == 0:
        return durations
    usual_spacing = float(np.median(within_period_diffs))
    max_interval = usual_spacing * _MAX_INTERVAL_GAP_FACTOR
    durations[armed_indices] = usual_spacing
    step_durations = np.where(
        same_period & (raw_diffs >= 0) & (raw_diffs <= max_interval),
        raw_diffs,
        usual_spacing,
    )
    durations[armed_indices[:-1]] = step_durations
    return durations


def _format_status_durations(armed_statuses: np.ndarray, armed_durations: np.ndarray) -> str:
    """Format each armed status's elapsed duration and share of armed time."""
    total = len(armed_statuses)
    total_seconds = float(np.sum(armed_durations))
    parts: list[str] = []
    for status in sorted(set(armed_statuses.tolist())):
        mask = armed_statuses == status
        seconds = float(np.sum(armed_durations[mask]))
        share = 100.0 * seconds / total_seconds if total_seconds > 0 else 100.0 * int(np.count_nonzero(mask)) / total
        parts.append(f"{_status_name(status)} {seconds:.1f} s ({share:.1f} %)")
    return ", ".join(parts)


@dataclass(frozen=True)
class _GroundClearance:
    """The ground clearance parameter of one rangefinder, in the units of the firmware that logged it."""

    param_name: str
    value: float  # in the parameter's own units, like its documented range
    units_per_metre: float  # 100 for RNGFNDn_GNDCLEAR (cm), 1 for RNGFNDn_GNDCLR (m)
    lowest: float
    highest: float

    @property
    def metres(self) -> float:
        return self.value / self.units_per_metre


@dataclass(frozen=True)
class _ArmedTime:
    """When each RFND sample was taken, relative to the arming and disarming of the vehicle."""

    periods: np.ndarray  # index of the armed period each sample is in, -1 while disarmed
    before_arming: np.ndarray  # True until the first arming in the log


class _RangefinderStepMixin(BaseLogModel):
    """Resolve the configuration step and name for rangefinder findings."""

    def resolve_message_step(self, message_name: str, fallback_name: str) -> tuple[str, str]:
        """
        Fall back to the step that sets RNGFND1_TYPE when no step documents RFND.

        No shipped configuration step lists RFND in related_bin_messages.
        """
        step, name = super().resolve_message_step(message_name, fallback_name)
        if not step and message_name == _RFND:
            step = self.step_for_parameter("RNGFND1_TYPE")
        return step, name

    def rangefinder_step(self) -> tuple[str, str]:
        """Return the configuration step and display name for rangefinder findings."""
        return self.resolve_message_step(_RFND, _("Rangefinder"))

    def configured_instances(self) -> list[int]:
        """Return the rangefinders whose RNGFNDn_TYPE is set in the logged parameters."""
        return [
            instance
            for instance, label in enumerate(_INSTANCE_LABELS)
            if self.parameters.get(f"RNGFND{label}_TYPE", 0) not in (0, None)
        ]


class RangefinderLogAvailabilityModel(_RangefinderStepMixin, BaseLogAvailabilityModel):
    """
    Checks presence and readability of rangefinder (RFND) data.

    Not applicable when no RNGFNDn_TYPE is set and the log has no RFND rows.
    """

    def check(self) -> LogAvailabilityResult:
        step, name = self.rangefinder_step()
        records = self.log_data.get_message_columns(_RFND)
        if records is not None and len(records) > 0:
            issues = self.check_fields_present(_RFND, ("TimeUS", "Instance", "Dist", "Stat"))
            issues += self._undetected_issues(step)
            return self.build_result(issues, name, related_step=step)

        if not self.configured_instances():
            return LogAvailabilityResult(
                available=False,
                state=LogAvailabilityState.INFO,
                reason=_("No rangefinder is configured, no RNGFNDn_TYPE is set"),
                issues=[],
                name=name,
                related_step=step,
            )

        bit_name = _RFND_LOG_BIT_NAMES.get(self.log_data.vehicle_type or "", "")
        reason, issues, _bitmask_disabled = self.diagnose_bitmask_absence(
            _RFND,
            bit_name,
            name,
            not_logged_hint=_(
                "ArduPilot logs RFND only for rangefinders it detected, so check the rangefinder's wiring and settings"
            ),
        )
        return LogAvailabilityResult(
            available=False, state=LogAvailabilityState.WARNING, reason=reason, issues=issues, name=name, related_step=step
        )

    def _undetected_issues(self, step: str) -> list[AvailabilityIssue]:
        """Return an issue for each configured rangefinder without RFND rows, in a log that has rows of another one."""
        if not self.field_available(_RFND, "Instance"):
            return []
        logged = set(np.asarray(self.log_data.get_field(_RFND, "Instance")).astype(int).tolist())
        message = _("Rangefinder {label} is configured but was not detected, check its wiring and settings")
        return [
            AvailabilityIssue(message.format(label=_instance_label(instance)), step)
            for instance in self.configured_instances()
            if instance not in logged
        ]


class RangefinderLogAnalysis(_RangefinderStepMixin, BaseLogAnalysisModel):
    """Reports each rangefinder's status while armed and compares its reading before arming with the ground clearance."""

    def analyse(self) -> LogAnalysisResult:
        step, availability_name = self.rangefinder_step()
        # the GUI pairs an analysis with its availability check by "<availability name> Analysis"
        name = _("{name} Analysis").format(name=availability_name)
        records = self.log_data.get_message_columns(_RFND)
        if records is None or len(records) == 0:
            return LogAnalysisResult(available=False, outcomes=[], name=name, reason=_("No RFND data available for analysis"))
        if not all(self.field_available(_RFND, field) for field in ("TimeUS", "Instance", "Dist", "Stat")):
            return LogAnalysisResult(
                available=False,
                outcomes=[],
                name=name,
                reason=_("RFND records lack the TimeUS, Instance, Dist or Stat fields"),
            )

        time_seconds = np.asarray(self.log_data.get_field(_RFND, "TimeUS"), dtype=float)
        armed_time = self._arm_message_time(time_seconds)
        reason = _("Rangefinder analysis complete")
        if armed_time is None:
            armed_time = self._powr_safety_time(time_seconds)
            if armed_time is None:
                reason = _("No ARM message and no POWR Safety field, so the armed time is unknown")
                return LogAnalysisResult(available=False, outcomes=[], name=name, reason=reason)
            reason = f"{reason}; {_('No ARM message; armed time taken from the POWR Safety field')}"

        instances = np.asarray(self.log_data.get_field(_RFND, "Instance")).astype(int)
        outcomes: list[LogAnalysis] = []
        for instance in sorted(set(instances.tolist())):
            selected = instances == instance
            outcomes += self._instance_outcomes(instance, selected, time_seconds, armed_time.periods, step)
            outcomes += self._ground_clearance_outcomes(instance, selected, armed_time.before_arming[selected], step)
        return LogAnalysisResult(available=True, outcomes=outcomes, name=name, reason=reason, related_step=step)

    def _arm_message_time(self, time_seconds: np.ndarray) -> _ArmedTime | None:
        """
        Return the armed time of the samples from the ARM rows, or None when the log has none.

        Samples before the first ARM row take the opposite of its state, so a log that starts armed (its first row is a
        disarm) counts as armed until then. The last state lasts to the end of the log.
        """
        if not (self.field_available("ARM", "ArmState") and self.field_available("ARM", "TimeUS")):
            return None
        arm_times = np.asarray(self.log_data.get_field("ARM", "TimeUS"), dtype=float)
        if len(arm_times) == 0:
            return None
        states = np.asarray(self.log_data.get_field("ARM", "ArmState")) != 0
        return self._armed_time_at(time_seconds, arm_times, states, armed_at_start=not states[np.argmin(arm_times)])

    def _powr_safety_time(self, time_seconds: np.ndarray) -> _ArmedTime | None:
        """
        Return the armed time of the samples from the armed bit of the POWR rows, for logs without ARM rows.

        Samples before the first POWR row take its state. None when there is no POWR Safety.
        """
        if not (self.field_available(_POWR, "Safety") and self.field_available(_POWR, "TimeUS")):
            return None
        powr_times = np.asarray(self.log_data.get_field(_POWR, "TimeUS"), dtype=float)
        if len(powr_times) == 0:
            return None
        states = (np.asarray(self.log_data.get_field(_POWR, "Safety")).astype(int) & _SAFETY_ARMED) != 0
        return self._armed_time_at(time_seconds, powr_times, states, armed_at_start=bool(states[np.argmin(powr_times)]))

    @staticmethod
    def _armed_time_at(
        time_seconds: np.ndarray, row_times: np.ndarray, row_states: np.ndarray, *, armed_at_start: bool
    ) -> _ArmedTime:
        """
        Return the armed time of each sample, from the last row at or before it.

        The arming is followed on the rows, because the log may have no samples during a flight or between two flights.
        """
        order = np.argsort(row_times, kind="stable")
        states = np.concatenate(([armed_at_start], row_states[order]))
        last_row = np.searchsorted(row_times[order], time_seconds, side="right")
        return _ArmedTime(
            periods=np.where(states, np.cumsum(~states), -1)[last_row],
            before_arming=~np.logical_or.accumulate(states)[last_row],
        )

    def _instance_outcomes(
        self, instance: int, selected: np.ndarray, time_seconds: np.ndarray, armed_periods: np.ndarray, step: str
    ) -> list[LogAnalysis]:
        times = time_seconds[selected]
        statuses = np.asarray(self.log_data.get_field(_RFND, "Stat"))[selected].astype(int)
        periods = armed_periods[selected]

        outcomes = self._status_outcomes(instance, times, statuses, periods, step)
        outcomes += self._quality_outcomes(instance, selected, statuses, periods >= 0, step)
        return outcomes

    def _status_outcomes(
        self, instance: int, times: np.ndarray, statuses: np.ndarray, periods: np.ndarray, step: str
    ) -> list[LogAnalysis]:
        """Summarise the armed readings by status, and warn about each status the pre-arm check would refuse."""
        label = _instance_label(instance)
        armed = periods >= 0
        total = int(np.count_nonzero(armed))
        if total == 0:
            message = _("Rangefinder {label} has no readings while armed").format(label=label)
            return [LogAnalysis(message=message, related_step=step, severity="informational", instance=instance)]

        # Use actual per-reading armed intervals (capped at _MAX_INTERVAL_GAP_FACTOR * median)
        # so variable RFND spacing is preserved without letting long logging gaps distort durations.
        sample_durations = _armed_sample_durations(times, periods, armed)
        durations = _format_status_durations(statuses[armed], sample_durations[armed])
        summary = _("Rangefinder {label} time in each status while armed: {durations}").format(
            label=label, durations=durations
        )
        outcomes = [LogAnalysis(message=summary, related_step=step, severity="informational", instance=instance)]
        return outcomes + self._fault_outcomes(instance, times, statuses, periods, sample_durations, step)

    def _fault_statuses(self, label: str) -> tuple[int, ...]:
        """Return the statuses the pre-arm check would refuse for the type of this rangefinder."""
        if self.parameters.get(f"RNGFND{label}_TYPE") in _TYPES_WITH_NORMAL_NO_DATA:
            return (_STATUS_NOT_CONNECTED,)
        return (_STATUS_NOT_CONNECTED, _STATUS_NO_DATA)

    def _fault_outcomes(  # pylint: disable=too-many-arguments,too-many-positional-arguments
        self,
        instance: int,
        times: np.ndarray,
        statuses: np.ndarray,
        periods: np.ndarray,
        sample_durations: np.ndarray,
        step: str,
    ) -> list[LogAnalysis]:
        """Warn about each status the pre-arm check would refuse, when it happened while armed."""
        label = _instance_label(instance)
        armed = periods >= 0
        total = int(np.count_nonzero(armed))
        outcomes: list[LogAnalysis] = []
        for status in self._fault_statuses(label):
            faulty = np.flatnonzero(armed & (statuses == status))
            if len(faulty) == 0:
                continue
            # consecutive readings of this rangefinder with the same fault in the same armed period form one interval
            intervals = 1 + int(np.count_nonzero((np.diff(faulty) > 1) | (np.diff(periods[faulty]) != 0)))
            message = _(
                "Rangefinder {label} reported {status} while armed for about {seconds:.1f} s in {intervals} interval(s), "
                "{samples} of its {total} armed readings"
            ).format(
                label=label,
                status=_status_name(status),
                seconds=float(np.sum(sample_durations[faulty])),
                intervals=intervals,
                samples=len(faulty),
                total=total,
            )
            outcomes.append(
                LogAnalysis(
                    message=message,
                    timestamp_us=float(times[faulty[0]]) * 1e6,
                    end_timestamp_us=float(times[faulty[-1]]) * 1e6,
                    value=float(len(faulty)),
                    related_step=step,
                    severity="warning",
                    instance=instance,
                    evidence={"intervals": float(intervals), "samples": float(len(faulty))},
                )
            )
        return outcomes

    def _quality_outcomes(
        self, instance: int, selected: np.ndarray, statuses: np.ndarray, armed: np.ndarray, step: str
    ) -> list[LogAnalysis]:
        """Report the signal quality of the good armed readings, only when the driver reports one."""
        if not self.field_available(_RFND, "Quality"):
            return []
        quality = np.asarray(self.log_data.get_field(_RFND, "Quality"), dtype=float)[selected]
        reported = armed & (statuses == _STATUS_GOOD) & np.isfinite(quality) & (quality != _QUALITY_UNKNOWN)
        if not reported.any():
            return []
        message = _(
            "Rangefinder {label} signal quality of good armed readings: median {median:.0f} %, lowest {lowest:.0f} %"
        ).format(
            label=_instance_label(instance), median=float(np.median(quality[reported])), lowest=float(quality[reported].min())
        )
        return [
            LogAnalysis(
                message=message,
                value=float(np.median(quality[reported])),
                related_step=step,
                severity="informational",
                instance=instance,
            )
        ]

    def _ground_clearance_outcomes(
        self, instance: int, selected: np.ndarray, before_arming: np.ndarray, step: str
    ) -> list[LogAnalysis]:
        """
        Compare the median good reading before arming with the ground clearance, for a downward-facing rangefinder.

        Only the readings before the first arming count, because the vehicle may land on uneven ground.
        """
        label = _instance_label(instance)
        if self._orientation(instance, selected) != _ROTATION_PITCH_270:
            return []
        clearance = self._ground_clearance(label)
        if clearance is None:
            return []

        distances = np.asarray(self.log_data.get_field(_RFND, "Dist"), dtype=float)[selected]
        statuses = np.asarray(self.log_data.get_field(_RFND, "Stat"))[selected].astype(int)
        on_ground = before_arming & (statuses == _STATUS_GOOD) & np.isfinite(distances)
        if not on_ground.any():
            message = _(
                "Rangefinder {label} has no good readings before arming, so its reading on the ground "
                "was not compared with {param}"
            ).format(label=label, param=clearance.param_name)
            return [
                LogAnalysis(
                    message=message,
                    param_name=clearance.param_name,
                    related_step=step,
                    severity="informational",
                    instance=instance,
                )
            ]

        median = float(np.median(distances[on_ground]))
        # to the millimetre, because logged values are float32 and 0.2 m - 0.1 m is slightly more than 0.10 m
        if round(abs(median - clearance.metres), 3) <= _GROUND_CLEARANCE_TOLERANCE_M:
            message = _(
                "Rangefinder {label} read a median of {median:.2f} m on the ground before arming, "
                "within {tolerance:.2f} m of {param} ({clearance:.2f} m)"
            ).format(
                label=label,
                median=median,
                tolerance=_GROUND_CLEARANCE_TOLERANCE_M,
                param=clearance.param_name,
                clearance=clearance.metres,
            )
            return [
                LogAnalysis(
                    message=message,
                    value=median,
                    param_name=clearance.param_name,
                    related_step=step,
                    severity="informational",
                    instance=instance,
                )
            ]

        suggested = round(median * clearance.units_per_metre, 2 if clearance.units_per_metre == 1 else 0)
        message = _(
            "Rangefinder {label} read a median of {median:.2f} m on the ground before arming, but {param} is {clearance:.2f} m"
        ).format(label=label, median=median, param=clearance.param_name, clearance=clearance.metres)
        return [
            LogAnalysis(
                message=message,
                value=median,
                param_name=clearance.param_name,
                suggested_value=suggested if clearance.lowest <= suggested <= clearance.highest else None,
                related_step=step,
                severity="warning",
                instance=instance,
                evidence={clearance.param_name: clearance.value, "readings": float(np.count_nonzero(on_ground))},
            )
        ]

    def _orientation(self, instance: int, selected: np.ndarray) -> int | None:
        """Return the logged orientation of a rangefinder, or its RNGFNDn_ORIENT parameter when RFND has no Orient field."""
        if self.field_available(_RFND, "Orient"):
            orientations = np.asarray(self.log_data.get_field(_RFND, "Orient"))[selected]
            if len(orientations) > 0:
                return int(orientations[-1])
        value = self.parameters.get(f"RNGFND{_instance_label(instance)}_ORIENT")
        return None if value is None else int(value)

    def _ground_clearance(self, label: str) -> _GroundClearance | None:
        """Return the ground clearance parameter in the generation the log has: GNDCLR in m from 4.7, GNDCLEAR in cm before."""
        metres_name = f"RNGFND{label}_GNDCLR"
        if metres_name in self.parameters:
            return _GroundClearance(metres_name, float(self.parameters[metres_name]), 1.0, 0.05, 1.5)
        centimetres_name = f"RNGFND{label}_GNDCLEAR"
        if centimetres_name in self.parameters:
            return _GroundClearance(centimetres_name, float(self.parameters[centimetres_name]), 100.0, 5.0, 127.0)
        return None
