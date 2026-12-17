"""
Data models for MODE message availability check and flight mode change analysis.

ArduPilot writes MODE in AP_Logger_Backend::Write_Mode() as a critical block, so it is logged whenever logging is
active, with no LOG_BITMASK bit. Besides real mode changes, the vehicles write the current mode again when a log starts
(Copter, Plane and Rover) and when Copter arms. Setting Copter to the mode it is already in updates the stored reason
but logs nothing, so the arming record can show the same mode with a different reason. A record whose mode number
equals the previous record's is therefore not a mode change.

The Rsn field is a ModeReason value. ModeReason is shared by every vehicle (Plane since 4.0.4, Rover since 4.0.0),
and values are only ever appended: every Copter and Rover 4.x release and every Plane release from 4.0.4 matches
4.7.3, and Copter 3.6 uses the same numbers for 0 to 18. So one table decodes logs from any of them. Older Plane and
Rover releases numbered the reasons differently, but they are older than the firmware AMC supports.

SPDX-FileCopyrightText: 2024-2026 Amilcar do Carmo Lucas <amilcar.lucas@iav.de>

SPDX-FileCopyrightText: 2026 Omkar Sarkar <omkarsarkar24@gmail.com>

SPDX-FileCopyrightText: 2026 Arcco Chakraborty <f20250719@pilani.bits-pilani.ac.in>

SPDX-License-Identifier: GPL-3.0-or-later
"""

from dataclasses import dataclass
from enum import Enum

import numpy as np

from ardupilot_methodic_configurator import _
from ardupilot_methodic_configurator.log_analysis.data_model_availability_base import (
    AvailabilityIssue,
    BaseLogAnalysisModel,
    BaseLogAvailabilityModel,
    LogAvailabilityResult,
)
from ardupilot_methodic_configurator.log_analysis.data_model_log_analysis_result import LogAnalysis, LogAnalysisResult
from ardupilot_methodic_configurator.log_analysis.data_model_log_availability import LogAvailabilityState

_MODE = "MODE"


class ModeLogAvailabilityModel(BaseLogAvailabilityModel):
    """Checks presence of flight mode change data."""

    def check(self) -> LogAvailabilityResult:
        records = self.log_data.get_message_columns("MODE")
        if records is None or len(records) == 0:
            return self._diagnose_absence()

        issues: list[AvailabilityIssue] = []
        for check in (self.check_mode_fields,):
            issues += check()

        step, name = self.resolve_message_step("MODE", "MODE")
        return self.build_result(issues, name, related_step=step)

    def _diagnose_absence(self) -> LogAvailabilityResult:
        """
        Diagnose why MODE data is absent.

        MODE has no LOG_BITMASK bit - it should always be present. Absence is
        unexpected rather than a configuration choice.
        """
        step, name = self.resolve_message_step("MODE", "MODE")
        reason = _("MODE messages not found, this is unexpected since mode changes are always logged")
        issues = [AvailabilityIssue(_("No MODE messages found"), step)]
        return LogAvailabilityResult(
            available=False, state=LogAvailabilityState.WARNING, reason=reason, issues=issues, name=name, related_step=step
        )

    def check_mode_fields(self) -> list[AvailabilityIssue]:
        """Check that Mode/ModeNum/Rsn fields are present and have readable data."""
        return self.check_fields_present("MODE", ("Mode", "ModeNum", "Rsn"))


class ModeReasonKind(Enum):
    """Who or what changed the flight mode."""

    COMMANDED = "commanded"  # a person, through the radio, an auxiliary switch or a ground station link
    AUTOMATIC = "automatic"  # the vehicle, as part of normal operation
    FAILSAFE = "failsafe"  # the vehicle, in response to a failsafe or another protective check


@dataclass(frozen=True)
class ModeReasonInfo:
    """Description of one ModeReason value and who or what it says changed the mode."""

    description: str
    kind: ModeReasonKind = ModeReasonKind.AUTOMATIC


_COMMANDED = ModeReasonKind.COMMANDED
_FAILSAFE = ModeReasonKind.FAILSAFE

# ModeReason values from libraries/AP_Vehicle/ModeReason.h at ArduPilot Copter-4.7.3:
# https://github.com/ArduPilot/ardupilot/blob/d9c5097c3d8333435712ffed86bca8ce00c4bb46/libraries/AP_Vehicle/ModeReason.h#L19-L76
# The kind of each value follows the code that sets it at that commit: the failsafe and protective checks of Copter,
# Plane, Rover and Sub, and the radio, ground station, FrSky, DDS and auxiliary switch command paths. Values that no
# vehicle sets at that commit (7, 20, 34, 35, 54) are classified by their name.
MODE_REASONS: dict[int, ModeReasonInfo] = {
    0: ModeReasonInfo(_("no reason recorded")),  # Copter's flip mode returns to Stabilize with UNKNOWN
    1: ModeReasonInfo(_("radio command"), _COMMANDED),
    2: ModeReasonInfo(_("ground station command"), _COMMANDED),
    3: ModeReasonInfo(_("radio failsafe"), _FAILSAFE),
    4: ModeReasonInfo(_("battery failsafe"), _FAILSAFE),
    5: ModeReasonInfo(_("ground station failsafe"), _FAILSAFE),
    6: ModeReasonInfo(_("EKF failsafe"), _FAILSAFE),
    7: ModeReasonInfo(_("GPS glitch"), _FAILSAFE),
    8: ModeReasonInfo(_("mission complete")),
    9: ModeReasonInfo(_("landing aborted by raising the throttle")),
    10: ModeReasonInfo(_("fence breached"), _FAILSAFE),
    11: ModeReasonInfo(_("terrain failsafe"), _FAILSAFE),
    12: ModeReasonInfo(_("brake timeout")),
    13: ModeReasonInfo(_("flip complete")),
    14: ModeReasonInfo(_("ADS-B collision avoidance"), _FAILSAFE),
    15: ModeReasonInfo(_("ADS-B collision avoidance ended")),
    16: ModeReasonInfo(_("throw complete")),
    17: ModeReasonInfo(_("flight termination"), _FAILSAFE),
    18: ModeReasonInfo(_("toy mode")),
    19: ModeReasonInfo(_("crash failsafe"), _FAILSAFE),
    20: ModeReasonInfo(_("soaring with the motor running in FBWB")),
    21: ModeReasonInfo(_("soaring thermal detected")),
    22: ModeReasonInfo(_("soaring thermal estimate deteriorated")),
    23: ModeReasonInfo(_("VTOL transition failed"), _FAILSAFE),
    24: ModeReasonInfo(_("VTOL takeoff failed"), _FAILSAFE),
    25: ModeReasonInfo(_("failsafe"), _FAILSAFE),
    26: ModeReasonInfo(_("initial mode at start-up")),
    27: ModeReasonInfo(_("surfacing complete")),
    28: ModeReasonInfo(_("bad depth reading"), _FAILSAFE),
    29: ModeReasonInfo(_("leak failsafe"), _FAILSAFE),
    30: ModeReasonInfo(_("servo test")),
    31: ModeReasonInfo(_("start-up")),
    32: ModeReasonInfo(_("script")),
    33: ModeReasonInfo(_("requested initial mode unavailable")),
    34: ModeReasonInfo(_("autorotation started")),
    35: ModeReasonInfo(_("autorotation bailout")),
    36: ModeReasonInfo(_("soaring altitude too high")),
    37: ModeReasonInfo(_("soaring altitude too low")),
    38: ModeReasonInfo(_("soaring drift limit exceeded")),
    39: ModeReasonInfo(_("RTL complete, switching to VTOL landing")),
    40: ModeReasonInfo(_("RTL complete, switching to fixed-wing autoland")),
    41: ModeReasonInfo(_("mission command")),
    42: ModeReasonInfo(_("FrSky telemetry command"), _COMMANDED),
    43: ModeReasonInfo(_("returning to the previous mode after a fence breach")),
    44: ModeReasonInfo(_("QRTL instead of RTL")),
    45: ModeReasonInfo(_("Auto RTL exit")),
    46: ModeReasonInfo(_("loiter altitude reached, switching to QLAND")),
    47: ModeReasonInfo(_("already in VTOL flight, switching to QLAND")),
    48: ModeReasonInfo(_("radio failsafe recovery")),
    49: ModeReasonInfo(_("QLAND instead of RTL")),
    50: ModeReasonInfo(_("dead reckoning failsafe"), _FAILSAFE),
    51: ModeReasonInfo(_("takeoff failsafe"), _FAILSAFE),
    52: ModeReasonInfo(_("DDS command"), _COMMANDED),
    53: ModeReasonInfo(_("auxiliary switch"), _COMMANDED),
    54: ModeReasonInfo(_("fixed-wing autoland")),
    55: ModeReasonInfo(_("fence re-enabled")),
}


@dataclass(frozen=True)
class _ModeChange:
    """One change of flight mode, from the previous mode to `mode_number` for `reason`."""

    time_s: float
    previous_mode_number: int
    mode_number: int
    reason: int

    @property
    def reason_info(self) -> ModeReasonInfo:
        return MODE_REASONS.get(self.reason, ModeReasonInfo(_("reason {number}").format(number=self.reason)))


class ModeLogAnalysis(BaseLogAnalysisModel):
    """
    Explain the flight mode changes made while the vehicle was armed.

    Changes the vehicle made on its own are reported with the mode it left, the mode it entered and the logged
    reason: failsafe and protective responses as warnings, the others as informational. Changes commanded by the
    pilot or a ground station are only counted. The ERR analysis reports what triggered a failsafe; this analysis
    reports what the vehicle did in response.
    """

    def analyse(self) -> LogAnalysisResult:
        name = _("Flight Mode Analysis")
        step, _availability_name = self.resolve_message_step(_MODE, _MODE)
        records = self.log_data.get_message_columns(_MODE)
        if records is None or len(records) == 0:
            return LogAnalysisResult(available=False, outcomes=[], name=name, reason=_("No MODE data available for analysis"))
        for field_name in ("TimeUS", "ModeNum", "Rsn"):
            if not self.field_available(_MODE, field_name):
                reason = _("MODE records lack the {field} field").format(field=field_name)
                return LogAnalysisResult(available=False, outcomes=[], name=name, reason=reason)

        changes, skipped, readable = self._mode_changes()
        if not readable:
            reason = _("No MODE record has finite TimeUS, ModeNum and Rsn values")
            return LogAnalysisResult(available=False, outcomes=[], name=name, reason=reason)

        armed = self._armed_at(np.array([change.time_s for change in changes], dtype=float))
        if armed is not None:
            changes = [change for change, is_armed in zip(changes, armed, strict=True) if is_armed]

        automatic = [change for change in changes if change.reason_info.kind is not ModeReasonKind.COMMANDED]
        outcomes = [self._outcome(change, step) for change in automatic]
        reason = self._summary(len(changes), len(changes) - len(automatic), len(automatic), armed_time_known=armed is not None)
        if skipped:
            reason = _("{reason}; {skipped} MODE record(s) with non-finite values skipped").format(
                reason=reason, skipped=skipped
            )
        return LogAnalysisResult(available=True, outcomes=outcomes, name=name, reason=reason, related_step=step or None)

    def _mode_changes(self) -> tuple[list[_ModeChange], int, bool]:
        """
        Return the mode changes in time order, the number of unreadable records skipped, and whether any was readable.

        A record whose mode number equals the previous record's is the mode written again (at log start, or by Copter
        at arming), not a change.
        """
        time_s = np.asarray(self.log_data.get_field(_MODE, "TimeUS"), dtype=float)
        mode_numbers = np.asarray(self.log_data.get_field(_MODE, "ModeNum"), dtype=float)
        reasons = np.asarray(self.log_data.get_field(_MODE, "Rsn"), dtype=float)
        finite = np.isfinite(time_s) & np.isfinite(mode_numbers) & np.isfinite(reasons)
        skipped = int(np.count_nonzero(~finite))
        time_s, mode_numbers, reasons = time_s[finite], mode_numbers[finite], reasons[finite]

        changes: list[_ModeChange] = []
        previous: int | None = None
        for index in np.argsort(time_s, kind="stable"):
            mode_number = int(mode_numbers[index])
            if previous is not None and mode_number != previous:
                changes.append(_ModeChange(float(time_s[index]), previous, mode_number, int(reasons[index])))
            previous = mode_number
        return changes, skipped, len(time_s) > 0

    def _armed_at(self, times_s: np.ndarray) -> np.ndarray | None:
        """
        Return whether the vehicle was armed at each time, or None when the log has no usable ARM record.

        The state at a time is that of the last ARM record at or before it. Before the first ARM record the vehicle is
        armed when that record is a disarm: the log started armed, as it does with LOG_DISARMED=0. After the last ARM
        record the state lasts to the end of the log, so a log that ends armed (for example by a power loss) keeps its
        last changes.
        """
        if not (self.field_available("ARM", "TimeUS") and self.field_available("ARM", "ArmState")):
            return None
        arm_times = np.asarray(self.log_data.get_field("ARM", "TimeUS"), dtype=float)
        arm_states = np.asarray(self.log_data.get_field("ARM", "ArmState"), dtype=float)
        finite = np.isfinite(arm_times) & np.isfinite(arm_states)
        if not finite.any():
            return None
        order = np.argsort(arm_times[finite], kind="stable")
        arm_times, armed_states = arm_times[finite][order], arm_states[finite][order] != 0
        previous_record = np.searchsorted(arm_times, times_s, side="right") - 1
        armed: np.ndarray = np.where(previous_record >= 0, armed_states[np.maximum(previous_record, 0)], not armed_states[0])
        return armed

    def _outcome(self, change: _ModeChange, step: str) -> LogAnalysis:
        info = change.reason_info
        return LogAnalysis(
            message=_("Switched from {previous} to {mode}: {reason}").format(
                previous=self.flight_mode_name(change.previous_mode_number),
                mode=self.flight_mode_name(change.mode_number),
                reason=info.description,
            ),
            timestamp_us=change.time_s * 1e6,
            value=float(change.mode_number),
            related_step=step or None,
            severity="warning" if info.kind is ModeReasonKind.FAILSAFE else "informational",
            source=_MODE,
            evidence={"ModeNum": float(change.mode_number), "Rsn": float(change.reason)},
        )

    @staticmethod
    def _summary(total: int, commanded: int, automatic: int, *, armed_time_known: bool) -> str:
        if not total:
            return _("No flight mode changes while armed") if armed_time_known else _("No flight mode changes in the log")
        if armed_time_known:
            return _(
                "{total} flight mode change(s) while armed: {commanded} commanded by the pilot or a ground station, "
                "{automatic} automatic"
            ).format(total=total, commanded=commanded, automatic=automatic)
        counts = _(
            "{total} flight mode change(s) in the log: {commanded} commanded by the pilot or a ground station, "
            "{automatic} automatic"
        ).format(total=total, commanded=commanded, automatic=automatic)
        return _("{counts}; no ARM message, so the armed time is unknown and every change was used").format(counts=counts)
