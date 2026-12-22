"""
Rangefinder (RFND) availability and analysis models.

RangeFinder::Log_RFND() writes one RFND row per rangefinder backend that ArduPilot allocated, so a configured
rangefinder that was never detected has no RFND rows. The rows are logged under a LOG_BITMASK bit that each vehicle
chooses: Control Tuning (CTUN) on Copter, Rangefinder on Plane and Rover.

Up to ArduPilot 4.6 RFND.Dist is a uint16 in centimetres with a fixed-point multiplier; from 4.7 it is a float in
metres. LogData returns metres for both. RFND.Stat is the RangeFinder::Status enum, and RFND.Quality is -1 when the
driver does not report a signal quality.

Before arming, RangeFinder::prearm_healthy() fails for NotConnected and NoData and accepts OutOfRangeLow,
OutOfRangeHigh and Good, so the analysis warns only about the first two. The ground clearance parameter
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
    LogAvailabilityResult,
    LogAvailabilityState,
)

_RFND = "RFND"
_POWR = "POWR"

# RangeFinder::Status in libraries/AP_RangeFinder/AP_RangeFinder.h
_STATUS_NAMES: dict[int, str] = {
    0: "NotConnected",
    1: "NoData",
    2: "OutOfRangeLow",
    3: "OutOfRangeHigh",
    4: "Good",
}
_STATUS_GOOD = 4
# RangeFinder::prearm_healthy() refuses to arm with these, so they are a fault when they happen while armed
_FAULT_STATUSES = (0, 1)

_ROTATION_PITCH_270 = 25  # facing down; the only orientation the ground clearance applies to
_QUALITY_UNKNOWN = -1

# AP_Logger::Write_Power() sets bit 2 of the POWR Safety field while the vehicle is soft-armed
_SAFETY_ARMED = 4

# The parameter groups are RNGFND1_ to RNGFND9_ and RNGFNDA_ for the tenth rangefinder
_INSTANCE_LABELS = "123456789A"

# LOG_BITMASK bit names, as documented in apm.pdef.xml, that RangeFinder::set_log_rfnd_bit() gets on each vehicle
_RFND_LOG_BIT_NAMES: dict[str, str] = {
    "ArduCopter": "Control Tuning",
    "Heli": "Control Tuning",
    "ArduPlane": "Rangefinder",
    "Rover": "Rangefinder",
}

# ArduPilot has no tolerance of its own for the ground clearance. This one is a judgement call, not a sensor
# specification, meant to report only a clearly wrong parameter.
_GROUND_CLEARANCE_TOLERANCE_M = 0.10


def _instance_label(instance: int) -> str:
    """Return the rangefinder number ArduPilot uses in its parameter names and messages, 1 to 9 then A."""
    return _INSTANCE_LABELS[instance] if 0 <= instance < len(_INSTANCE_LABELS) else str(instance + 1)


def _status_name(status: int) -> str:
    return _STATUS_NAMES.get(status, str(status))


@dataclass(frozen=True)
class _GroundClearance:
    """The ground clearance parameter of one rangefinder, in the units of the firmware that logged it."""

    param_name: str
    metres: float
    units_per_metre: float  # 100 for RNGFNDn_GNDCLEAR (cm), 1 for RNGFNDn_GNDCLR (m)
    lowest: float  # the parameter's documented range, in its own units
    highest: float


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
        armed = self._armed_mask(time_seconds)
        reason = _("Rangefinder analysis complete")
        if armed is None:
            armed = self._safety_armed_mask(time_seconds)
            if armed is None:
                reason = _("No ARM message and no POWR Safety field, so the armed time is unknown")
                return LogAnalysisResult(available=False, outcomes=[], name=name, reason=reason)
            reason = f"{reason}; {_('No ARM message; armed time taken from the POWR Safety field')}"

        # only until the first arming: after a flight the vehicle may have landed on uneven ground
        before_arming = ~np.logical_or.accumulate(armed)
        instances = np.asarray(self.log_data.get_field(_RFND, "Instance")).astype(int)
        outcomes: list[LogAnalysis] = []
        for instance in sorted(set(instances.tolist())):
            selected = instances == instance
            outcomes += self._instance_outcomes(instance, selected, time_seconds, armed, step)
            outcomes += self._ground_clearance_outcomes(instance, selected, before_arming[selected], step)
        return LogAnalysisResult(available=True, outcomes=outcomes, name=name, reason=reason, related_step=step)

    def _armed_mask(self, time_seconds: np.ndarray) -> np.ndarray | None:
        """
        Return whether the vehicle was armed at each sample, from the last ARM row at or before it.

        Samples before the first ARM row take the opposite of its state, so a log that starts armed (its first row is a
        disarm) counts as armed until then. The last state lasts to the end of the log.
        """
        if not (self.field_available("ARM", "ArmState") and self.field_available("ARM", "TimeUS")):
            return None
        arm_times = np.asarray(self.log_data.get_field("ARM", "TimeUS"), dtype=float)
        if len(arm_times) == 0:
            return None
        order = np.argsort(arm_times, kind="stable")
        states = np.asarray(self.log_data.get_field("ARM", "ArmState"))[order] != 0
        last_row = np.searchsorted(arm_times[order], time_seconds, side="right") - 1
        armed: np.ndarray = np.where(last_row < 0, not states[0], states[np.maximum(last_row, 0)])
        return armed

    def _safety_armed_mask(self, time_seconds: np.ndarray) -> np.ndarray | None:
        """
        Return whether the vehicle was armed at each sample, from the armed bit of the last POWR row at or before it.

        For logs without ARM rows. Samples before the first POWR row take its state. None when there is no POWR Safety.
        """
        if not (self.field_available(_POWR, "Safety") and self.field_available(_POWR, "TimeUS")):
            return None
        powr_times = np.asarray(self.log_data.get_field(_POWR, "TimeUS"), dtype=float)
        if len(powr_times) == 0:
            return None
        order = np.argsort(powr_times, kind="stable")
        states = (np.asarray(self.log_data.get_field(_POWR, "Safety"))[order].astype(int) & _SAFETY_ARMED) != 0
        last_row = np.searchsorted(powr_times[order], time_seconds, side="right") - 1
        armed: np.ndarray = states[np.maximum(last_row, 0)]
        return armed

    def _instance_outcomes(
        self, instance: int, selected: np.ndarray, time_seconds: np.ndarray, armed: np.ndarray, step: str
    ) -> list[LogAnalysis]:
        times = time_seconds[selected]
        statuses = np.asarray(self.log_data.get_field(_RFND, "Stat"))[selected].astype(int)
        instance_armed = armed[selected]

        outcomes = self._status_outcomes(instance, times, statuses, instance_armed, step)
        outcomes += self._quality_outcomes(instance, selected, statuses, instance_armed, step)
        return outcomes

    def _status_outcomes(
        self, instance: int, times: np.ndarray, statuses: np.ndarray, armed: np.ndarray, step: str
    ) -> list[LogAnalysis]:
        """Summarise the armed readings by status, and warn about each status the pre-arm check would refuse."""
        label = _instance_label(instance)
        total = int(np.count_nonzero(armed))
        if total == 0:
            message = _("Rangefinder {label} has no readings while armed").format(label=label)
            return [LogAnalysis(message=message, related_step=step, severity="informational", instance=instance)]

        # readings times their usual spacing, so that gaps in the log do not count as time in a status
        seconds_per_reading = float(np.median(np.diff(times))) if len(times) > 1 else 0.0
        counts = {
            status: int(np.count_nonzero(armed & (statuses == status))) for status in sorted(set(statuses[armed].tolist()))
        }
        durations = ", ".join(
            f"{_status_name(status)} {count * seconds_per_reading:.1f} s ({100.0 * count / total:.1f} %)"
            for status, count in counts.items()
        )
        summary = _("Rangefinder {label} time in each status while armed: {durations}").format(
            label=label, durations=durations
        )
        outcomes = [LogAnalysis(message=summary, related_step=step, severity="informational", instance=instance)]
        return outcomes + self._fault_outcomes(instance, times, statuses, armed, seconds_per_reading, step)

    @staticmethod
    def _fault_outcomes(  # pylint: disable=too-many-arguments,too-many-positional-arguments
        instance: int, times: np.ndarray, statuses: np.ndarray, armed: np.ndarray, seconds_per_reading: float, step: str
    ) -> list[LogAnalysis]:
        """Warn about each status the pre-arm check would refuse, when it happened while armed."""
        label = _instance_label(instance)
        total = int(np.count_nonzero(armed))
        outcomes: list[LogAnalysis] = []
        for status in _FAULT_STATUSES:
            faulty = np.flatnonzero(armed & (statuses == status))
            if len(faulty) == 0:
                continue
            # consecutive readings of this rangefinder with the same fault form one interval
            intervals = 1 + int(np.count_nonzero(np.diff(faulty) > 1))
            message = _(
                "Rangefinder {label} reported {status} while armed for about {seconds:.1f} s in {intervals} interval(s), "
                "{samples} of its {total} armed readings"
            ).format(
                label=label,
                status=_status_name(status),
                seconds=len(faulty) * seconds_per_reading,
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
        """Compare the median good reading before arming with the ground clearance, for a downward-facing rangefinder."""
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
        if abs(median - clearance.metres) <= _GROUND_CLEARANCE_TOLERANCE_M:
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
                evidence={clearance.param_name: clearance.metres, "readings": float(np.count_nonzero(on_ground))},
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
            return _GroundClearance(centimetres_name, float(self.parameters[centimetres_name]) / 100.0, 100.0, 5.0, 127.0)
        return None
